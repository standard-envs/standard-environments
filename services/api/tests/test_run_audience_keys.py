"""Run visibility as audience keys names exactly the runs the old predicate did, for
every kind of reader and every way a run is shared, hidden or graded."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _benchmark,
    _digest,
    _group,
    _slot_revision,
    _trial,
)
from shared_job_walk_up_support import _lineage, _walked
from skill2env_support import add_generation, stamp_historical_unapproved_tasks
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    CustomBenchmarkTask,
    DraftRevision,
    DraftRevisionRun,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupTaskRevision,
    Skill2EnvTaskOrigin,
    Task,
    TaskDraft,
    TaskShare,
    Trial,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.task_run_returns import TaskRunReturn
from ge_api.services.benchmark_access import shared_job
from ge_api.services.run_visibility import (
    AUDIENCES,
    job_visible_to,
    keyed_runs_visible,
    run_audience_keys,
    run_live_checks,
    viewer_run_keys,
)
from ge_api.services.trial_policy import completed_graded_run
from ge_api.services.visibility import job_evidence_allowed, ran_a_draft, returned_fork
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


def _old_job_visible_to(principal: Principal | None) -> sa.ColumnElement[bool]:
    """`job_visible_to` as it stood before audience keys, verbatim: the oracle."""
    generated = (
        sa.exists()
        .where(
            Skill2EnvTaskOrigin.task_id == JobSubmission.task_id,
            Skill2EnvTaskOrigin.security_approved_at.is_(None),
        )
        .correlate(JobSubmission)
    )
    draft = ran_a_draft(JobSubmission.job_id).correlate(JobSubmission)
    if principal is None:
        return sa.and_(
            sa.exists()
            .where(
                Task.task_id == JobSubmission.task_id,
                sa.or_(Task.visibility == TaskVisibility.BENCHMARK, returned_fork()),
            )
            .correlate(JobSubmission),
            completed_graded_run(),
            JobSubmission.purged_at.is_(None),
            job_evidence_allowed(principal),
            ~generated,
            ~draft,
        )
    if principal.is_admin:
        return job_evidence_allowed(principal)
    own = JobSubmission.submitted_by == principal.user_id
    # Load-bearing: an outer query may join Task; this correlate keeps the
    # EXISTS's Task local instead of binding it to that outer FROM.
    public_task = (
        sa.exists()
        .where(
            sa.and_(
                Task.task_id == JobSubmission.task_id,
                sa.or_(
                    Task.visibility == TaskVisibility.BENCHMARK,
                    sa.and_(
                        Task.visibility == TaskVisibility.LISTED,
                        Task.state == ReviewState.ACCEPTED,
                    ),
                    returned_fork(),
                ),
            )
        )
        .correlate(JobSubmission)
    )
    return sa.and_(
        job_evidence_allowed(principal),
        sa.or_(
            own,
            shared_job(principal, JobSubmission.job_id),
            sa.and_(public_task, ~generated, ~draft),
        ),
    )


READER = "dev-lab"
VIEWERS = {
    "visitor": None,
    "grant-less account": Principal(user_id="runs-keys-nobody", role=Role.CONTRIBUTOR),
    "benchmark owner": Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
    "benchmark grantee": Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    "published-benchmark reader": Principal(user_id=READER, role=Role.LAB),
    "operator": Principal(user_id=ADMIN, role=Role.ADMIN),
}


def _sql(clause: sa.ColumnElement[bool]) -> str:
    """The Postgres text of a job read filtered by *clause*, values inlined."""
    statement = sa.select(JobSubmission.job_id).where(clause)
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.mark.parametrize("viewer", ["visitor", "grant-less account", "operator"])
def test_the_rule_sends_the_sql_the_old_predicate_sent(viewer):
    """Hot reads keep their SQL shape except for the migrated origin lookup."""
    principal = VIEWERS[viewer]
    expected = _sql(_old_job_visible_to(principal)).replace(
        "FROM skill2env_task_origins \n"
        "WHERE skill2env_task_origins.task_id = job_submissions.task_id AND "
        "skill2env_task_origins.security_approved_at IS NULL",
        "FROM tasks \nWHERE tasks.task_id = job_submissions.task_id AND "
        "tasks.generated_origin = 'unapproved'",
    )
    assert _sql(job_visible_to(principal)) == expected


async def _origin(session, *tasks: Task, approved: bool) -> None:
    """Mark *tasks* as Skill2Env output, security-approved or not."""
    generation = await add_generation(session, OWNER)
    if approved:
        for task in tasks:
            task.generated_origin = "approved"
    else:
        await stamp_historical_unapproved_tasks(session, *tasks)
    session.add_all(
        Skill2EnvTaskOrigin(
            task_id=task.task_id,
            digest=task.digest,
            generation_id=generation.generation_id,
            security_approved_at=datetime.now(UTC) if approved else None,
        )
        for task in tasks
    )
    await session.flush()


async def _ran_a_draft(session, job: JobSubmission, task: Task) -> None:
    """Bind *job* to a draft revision of *task*, as a draft-slot launch does."""
    draft_id, revision_id = uuid4(), uuid4()
    harbor = _digest(f"draft-{revision_id}")
    session.add(
        TaskDraft(
            draft_id=draft_id,
            contributor_id=OWNER,
            org=task.org,
            name=task.name,
            base_task_id=task.task_id,
            current_revision_id=revision_id,
        )
    )
    await session.flush()
    session.add(
        DraftRevision(
            revision_id=revision_id,
            draft_id=draft_id,
            parent_revision_id=None,
            sequence=1,
            manifest_digest=_digest(f"draft-archive-{revision_id}"),
            harbor_digest=harbor,
            created_by=OWNER,
        )
    )
    await session.flush()
    session.add(
        DraftRevisionRun(job_id=job.job_id, revision_id=revision_id, digest=harbor)
    )
    await session.flush()


async def _corpus(session, *, include_unapproved_skill2env_cases: bool = True):
    """Shared run corpus for every audience rule and the extra run groups.
    It includes approved and unapproved Skill2Env origins and group-held runs."""
    jobs, benchmark, successor = await _lineage(session)
    shared = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == jobs["launched"].job_id)
    )
    old = await session.get(Task, jobs["launched"].task_id)
    _, tasks = await _benchmark(session, 7)
    public, listed, unlisted, generated, approved, fork, gate = tasks
    for task in (public, generated, approved, gate):
        task.visibility = TaskVisibility.BENCHMARK
    listed.visibility = TaskVisibility.LISTED
    listed.state = unlisted.state = ReviewState.ACCEPTED
    fork.visibility = unlisted.visibility = TaskVisibility.PRIVATE
    await session.flush()
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            parent_task_id=public.task_id,
            fork_digest=fork.digest,
            parent_org=public.org,
            parent_name=public.name,
            parent_version=public.version,
        )
    )
    await _origin(session, approved, approved=True)
    if include_unapproved_skill2env_cases:
        await _origin(session, generated, gate, approved=False)

    async def run(name: str, task: Task, group=shared, **kwargs) -> JobSubmission:
        """One run of *task* outside any group unless *group* holds it."""
        kwargs.setdefault("member", group is not shared)
        jobs[name], _ = await _trial(session, group, task, **kwargs)
        return jobs[name]

    await run("visitor graded", public)
    await run("visitor ungraded", public, reward=None)
    await run("visitor failed", public, failed=True)
    (await run("purged", public)).purged_at = datetime.now(UTC)
    (await run("owner-only evidence", public)).harbor_job_config = {"owner_only": True}
    (await run("owner-only skill", public)).harbor_job_config = {
        "skill_overlay": {"owner_only": True}
    }
    await _ran_a_draft(session, await run("draft", public), public)
    await run("listed accepted", listed)
    await run("accepted, not listed", unlisted)
    await run("generated", generated)
    await run("approved generated", approved)
    await run("returned fork", fork)
    await run("returned fork ungraded", fork, reward=None)
    # No source trial names the version, so whether the step keeps the task is unknown.
    await run("retry of legacy parent", successor, retry_of=jobs["legacy parent"])
    (
        await run(
            "private under changed version",
            successor,
            retry_of=jobs["under changed version"],
        )
    ).harbor_job_config = {"owner_only": True}
    reader = await _group(session, benchmark, [old], submitted_by=READER)
    await run("reader's group run", old, group=reader, submitted_by=READER)
    await run("grantee's own", old, submitted_by=STRANGER)
    (
        await run("grantee's own private", old, submitted_by=STRANGER)
    ).harbor_job_config = {"owner_only": True}
    (await run("private in shared run", old, member=True)).harbor_job_config = {
        "owner_only": True
    }
    unapproved = await _group(session, benchmark, [old, gate])
    await run("unapproved group run", old, group=unapproved, submitted_by=ADMIN)
    # A group launch records owner-only when any child is private, so a sibling isn't.
    private = await _group(session, benchmark, [old])
    private.owner_only = True
    (await run("private group's private run", old, group=private)).harbor_job_config = {
        "owner_only": True
    }
    await run("owner-only group run", old, group=private)
    await _draft_slot_run(session, run, await _group(session, benchmark, [old]), old)
    await session.flush()
    return jobs, benchmark, successor


async def _draft_slot_run(session, run, group: RunGroup, task: Task) -> None:
    """A run of *group*'s draft slot for *task*, bound to the revision as a group
    launch binds each child job of that slot."""
    digest = await _slot_revision(session, group, task)
    revision_id = await session.scalar(
        sa.select(RunGroupTaskRevision.revision_id).where(
            RunGroupTaskRevision.group_id == group.group_id
        )
    )
    job = await run("draft slot run", task, group=group, digest=digest)
    session.add(
        DraftRevisionRun(job_id=job.job_id, revision_id=revision_id, digest=digest)
    )
    await session.flush()


async def _grant_state(session, benchmark, successor, state: str) -> None:
    """Move the shared benchmark into *state*: viewed, withdrawn, published (then
    archived or deleting), or its successor task shared with the grantee or a member."""
    closed = ("published, archived", "published, deleting")
    if state in ("withdrawn", "published", *closed):
        await session.execute(
            sa.delete(CustomBenchmarkShare).where(
                CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id
            )
        )
    if state in ("published", *closed):
        benchmark.visibility = "public"
        benchmark.published_at = datetime.now(UTC)
    if state == "published, archived":
        benchmark.archived_at = benchmark.updated_at = datetime.now(UTC)
    if state == "published, deleting":
        benchmark.deletion_started_at = datetime.now(UTC)
    if state == "successor readable":
        successor.visibility = TaskVisibility.SHARED
        session.add(
            TaskShare(
                task_id=successor.task_id,
                user_id=STRANGER,
                granted_by=OWNER,
                can_edit=False,
            )
        )
    if state == "another's successor in benchmark":
        # A member the owner did not write, run by its author: the owner holds the
        # benchmark's keys with no grant row, so only a grantee reads this version.
        successor.contributor_id = ADMIN
        for table in (JobSubmission, Trial):
            await session.execute(
                sa.update(table)
                .where(table.task_id == successor.task_id)
                .values(submitted_by=ADMIN)
            )
    if state.endswith("successor in benchmark"):
        # As saving the benchmark on the task's newer version writes its member row.
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=0,
                task_id=successor.task_id,
                task_digest=successor.digest,
            )
        )
    await session.flush()


async def _visible(session, jobs, clause) -> set[str]:
    """The jobs *clause* admits, by fixture name, or by id for any unnamed job."""
    names = {job.job_id: name for name, job in jobs.items()}
    ids = await session.scalars(sa.select(JobSubmission.job_id).where(clause))
    return {names.get(job_id, str(job_id)) for job_id in ids}


STATES = [
    "view",
    "withdrawn",
    "published",
    "published, archived",
    "published, deleting",
    "successor readable",
    "successor in benchmark",
    "another's successor in benchmark",
]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", list(VIEWERS))
async def test_audience_keys_name_the_runs_the_old_predicate_named(
    session, users, viewer, state
):
    """The rewritten predicate and the key match each equal the old predicate."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    expected = await _visible(session, jobs, _old_job_visible_to(principal))
    keys = await viewer_run_keys(session, principal)
    assert await _visible(session, jobs, job_visible_to(principal)) == expected
    assert (
        await _visible(session, jobs, keyed_runs_visible(principal, keys)) == expected
    )


#: The viewers with an account row, so a stored list.
STORED = ["benchmark owner", "benchmark grantee", "published-benchmark reader"]
#: Per reader and state, the runs no stored key names and the live check lends: the
#: reader reaches the later version's task by a grant of it or of its private benchmark.
_CROSSED = {"changed version", "under changed version", "retry of legacy parent"}
LIVE_ONLY = {
    ("benchmark grantee", "successor readable"): _CROSSED,
    ("benchmark grantee", "successor in benchmark"): _CROSSED,
    ("benchmark grantee", "another's successor in benchmark"): _CROSSED,
}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("viewer", [*STORED, "operator"])
async def test_a_stored_list_alone_names_the_runs_the_old_predicate_named(
    session, users, viewer, state
):
    """An account's `users.permissions`, with no read-time step, match the runs the old
    predicate named, less the runs only the live per-reader check lends."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    principal = VIEWERS[viewer]
    expected = await _visible(session, jobs, _old_job_visible_to(principal))
    held = await session.scalar(
        sa.select(User.permissions).where(User.user_id == principal.user_id)
    )
    keys = run_audience_keys()
    keyed = await _visible(
        session,
        jobs,
        JobSubmission.job_id.in_(sa.select(keys.c.job_id).where(keys.c.key.in_(held))),
    )
    assert keyed <= expected
    assert expected - keyed == LIVE_ONLY.get((viewer, state), set())


@pytest.mark.parametrize("route", ["private member", "published member", "listed"])
async def test_a_share_crosses_to_a_version_only_when_every_account_reads_it(
    session, users, route
):
    """A run on a later version of a shared run's task takes the benchmark's keys when
    every account reads that version (a published member, a listing), and else none."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, "successor readable")
    crossing = [
        jobs[name].job_id for name in ("changed version", "retry of legacy parent")
    ]
    keys = run_audience_keys()
    read = sa.select(keys.c.job_id, keys.c.key).where(
        keys.c.job_id.in_(crossing), keys.c.key.like("bench%")
    )
    assert (await session.execute(read)).all() == []

    expected = set()
    if route == "listed":
        successor.visibility = TaskVisibility.LISTED
        successor.state = ReviewState.ACCEPTED
        await session.flush()
        expected = {f"bench:{benchmark.benchmark_id}"}
    else:
        await _grant_state(session, benchmark, successor, "successor in benchmark")
    if route == "published member":
        await _grant_state(session, benchmark, successor, "published")
        expected = {f"bench:{benchmark.benchmark_id}", "bench:open"}
    assert set((await session.execute(read)).tuples()) == {
        (job_id, key) for job_id in crossing for key in expected
    }


SEEN = {
    ("visitor", "view"): (
        {"visitor graded", "returned fork", "approved generated"},
        {"visitor ungraded", "visitor failed", "purged", "owner-only evidence"}
        | {"owner-only skill", "draft", "generated", "listed accepted", "launched"}
        | {"returned fork ungraded"},
    ),
    ("grant-less account", "view"): (
        {"listed accepted", "visitor ungraded", "purged", "returned fork"}
        | {"returned fork ungraded"},
        {"accepted, not listed", "draft", "generated", "owner-only evidence"}
        | {"launched"},
    ),
    ("benchmark grantee", "view"): (
        {"launched", "replacement", "grantee's own", "grantee's own private"},
        {"unapproved group run", "private in shared run", "changed version"}
        | {"retry of legacy parent", "owner-only group run", "draft slot run"},
    ),
    ("benchmark grantee", "successor readable"): (
        {"changed version", "under changed version", "retry of legacy parent"},
        {"unapproved group run", "private under changed version"},
    ),
    ("benchmark owner", "view"): (
        {"unapproved group run", "launched", "draft", "owner-only evidence"}
        | {"owner-only group run", "draft slot run", "reader's group run"},
        {"grantee's own private"},
    ),
    ("published-benchmark reader", "published"): (
        {"launched", "regrade"},
        {"unapproved group run", "private in shared run", "changed version"}
        | {"owner-only group run", "draft slot run"},
    ),
    ("published-benchmark reader", "published, archived"): (
        {"reader's group run"},
        {"launched", "regrade"},
    ),
    ("published-benchmark reader", "published, deleting"): (
        {"reader's group run"},
        {"launched", "regrade"},
    ),
    ("operator", "view"): (
        {"unapproved group run", "draft", "generated", "accepted, not listed"}
        | {"owner-only group run", "draft slot run"},
        {"owner-only evidence", "private in shared run", "grantee's own private"}
        | {"private group's private run"},
    ),
}


@pytest.mark.parametrize(("viewer", "state"), list(SEEN))
async def test_the_corpus_reaches_every_clause_of_the_rule(
    session, users, viewer, state
):
    """Each audience, share and refusal the equivalence test compares is exercised."""
    jobs, benchmark, successor = await _corpus(session)
    await _grant_state(session, benchmark, successor, state)
    seen = await _visible(session, jobs, _old_job_visible_to(VIEWERS[viewer]))
    shown, hidden = SEEN[(viewer, state)]
    assert shown <= seen
    assert not hidden & seen


async def test_only_jobs_whose_lineage_leaves_their_task_are_checked_live(
    session, users
):
    """A share across a task change depends on the reader: only those skip keys."""
    jobs, _, _ = await _corpus(session)
    live = await _visible(session, jobs, JobSubmission.job_id.in_(run_live_checks()))
    assert live == {
        "changed version",
        "under changed version",
        "private under changed version",
        "legacy other task",
        "retry of legacy parent",
    }


def _unions(node: dict) -> int:
    """How many recursive walks an executed plan holds."""
    own = 1 if node["Node Type"] == "Recursive Union" else 0
    return own + sum(_unions(child) for child in node.get("Plans", ()))


async def test_the_key_walk_starts_only_from_jobs_naming_a_parent(session, users):
    """Keys and live checks walk from the eight jobs that name a parent, however many
    jobs the runs hold, and one keyed read builds that walk once."""
    jobs, _, _ = await _lineage(session)
    group = await session.scalar(
        sa.select(RunGroup)
        .join(RunGroupJob, RunGroupJob.group_id == RunGroup.group_id)
        .where(RunGroupJob.job_id == jobs["launched"].job_id)
    )
    task = await session.get(Task, jobs["retry"].task_id)
    for _ in range(40):
        await _trial(session, group, task)
    await session.flush()
    held = run_audience_keys()
    # Each walk's rows: retry 2, its retry 3, regrade 2, the changed version 4, the job
    # under it 5, the legacy pair 2 and 2, the unshared run's retry 2.
    assert (
        0 < await _walked(session, sa.select(sa.func.count()).select_from(held)) <= 22
    )
    assert 0 < await _walked(session, run_live_checks()) <= 22
    reader = VIEWERS["benchmark grantee"]
    keyed = sa.select(sa.func.count()).where(
        keyed_runs_visible(reader, await viewer_run_keys(session, reader))
    )
    compiled = keyed.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = await session.scalar(sa.text(f"EXPLAIN (FORMAT JSON) {compiled}"))
    plan = json.loads(plan) if isinstance(plan, str) else plan
    # The lineage walk once, and `shared_job`'s own walk for the live checks.
    assert _unions(plan[0]["Plan"]) == 2


async def test_each_audience_holds_the_narrower_ones(session, users):
    """`AUDIENCES` runs narrowest first: each wider audience reaches every run a
    narrower one does, so keying a run by its first audience loses no viewer."""
    jobs, _, _ = await _corpus(session)
    reached = [await _visible(session, jobs, build()) for build in AUDIENCES.values()]
    for narrow, wide in zip(reached, reached[1:], strict=False):
        assert narrow < wide
