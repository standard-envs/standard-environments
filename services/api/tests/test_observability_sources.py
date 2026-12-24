"""Snapshot source builders and the size gate: grading joins, 404s and limits."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CompletedRound,
    Job,
    JobEnv,
    JobSubmission,
    Task,
    Trial,
    TrialCriterionResult,
    TrialMetricProjection,
    TrialReward,
)
from ge_api.db.tables.authoring import DraftRevisionRun
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.services import observability
from ge_api.services.run_groups import RunGroupNotFound
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
TOO_BIG = "Comparison exceeds the snapshot size limit"
SOURCE_BUILDERS = (
    "_run_group_snapshot_sources",
    "_round_snapshot_sources",
    "_member_snapshot_sources",
)


def _sql(statement: Any) -> str:
    """A statement compiled for PostgreSQL, values inline, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _session() -> AsyncMock:
    """A mocked async session; each test scripts the reads it expects."""
    return AsyncMock(spec=AsyncSession)


def test_a_replacing_regrade_stands_for_the_root_trial_it_replaced() -> None:
    """The graded set is the trials plus the root each replacing regrade points at."""
    trial_id = uuid4()
    sql = _sql(observability._graded_by(Trial.trial_id.in_([trial_id])))

    assert sql.startswith(
        f"SELECT trials.trial_id FROM trials WHERE trials.trial_id IN ('{trial_id}') "
        "UNION SELECT job_submissions.retry_of_trial_id FROM job_submissions"
    )
    assert "job_submissions.grading_purpose = 'replace'" in sql
    assert sql.endswith("job_submissions.retry_of_trial_id IS NOT NULL")
    assert (
        "WHERE job_submissions.job_id IN (SELECT trials.job_id FROM trials "
        f"WHERE trials.trial_id IN ('{trial_id}')) AND "
    ) in sql


def test_additional_gradings_are_adding_jobs_that_retry_a_trial_or_its_root() -> None:
    """Only jobs that add a grade count, matched to the trials and their roots."""
    sql = _sql(observability._gradings_of(Trial.trial_id.in_([uuid4()])))

    assert sql.startswith(
        "SELECT job_submissions.job_id FROM job_submissions "
        "WHERE job_submissions.retry_of_trial_id IN (SELECT trials.trial_id"
    )
    assert "job_submissions.grading_purpose = 'replace'" in sql
    assert sql.endswith("AND job_submissions.grading_purpose = 'additional'")


def test_a_job_set_takes_the_additional_gradings_of_its_trials() -> None:
    """A group's jobs gain the gradings of their trials, beside the counted ones."""
    job_id = uuid4()
    jobs = sa.select(JobSubmission.job_id).where(JobSubmission.job_id == job_id)
    sql = _sql(observability._with_additional_gradings(jobs))
    own = (
        "SELECT job_submissions.job_id FROM job_submissions "
        f"WHERE job_submissions.job_id = '{job_id}'"
    )

    assert sql.startswith(
        f"{own} UNION SELECT job_submissions.job_id FROM job_submissions "
        "WHERE job_submissions.retry_of_trial_id IN (SELECT trials.trial_id "
        f"FROM trials WHERE trials.job_id IN ({own})"
    )
    assert sql.endswith("AND job_submissions.grading_purpose = 'additional'")


def test_a_member_set_takes_added_gradings_but_never_sibling_trials() -> None:
    """The members' jobs gain their gradings; the trial rule never widens to jobs."""
    trial_id = uuid4()
    members = f"trials.trial_id IN ('{trial_id}')"
    jobs, condition = observability._with_member_gradings(
        Trial.trial_id.in_([trial_id])
    )

    assert _sql(jobs).startswith(
        f"SELECT trials.job_id FROM trials WHERE {members} "
        "UNION SELECT job_submissions.job_id FROM job_submissions"
    )
    assert _sql(condition).startswith(
        f"{members} OR trials.job_id IN (SELECT job_submissions.job_id "
        "FROM job_submissions"
    )
    assert "trials.job_id IN (SELECT trials.job_id" not in _sql(condition)


async def test_no_trials_have_no_added_gradings_and_no_query() -> None:
    """An empty trial list answers an empty set without reading the database."""
    session = _session()

    assert await observability._added_gradings(session, OWNER, []) == set()
    session.scalars.assert_not_awaited()


async def test_added_gradings_skip_purged_jobs_and_ones_the_viewer_cannot_open() -> (
    None
):
    """A grading shows if its job is unpurged and visible, or its trial is theirs."""
    job_id = uuid4()
    session = _session()
    session.scalars.return_value = [job_id]

    got = await observability._added_gradings(session, OWNER, [Trial(trial_id=uuid4())])

    assert got == {job_id}
    sql = _sql(session.scalars.await_args.args[0])
    assert "job_submissions.grading_purpose = 'additional' AND" in sql
    assert "AND job_submissions.purged_at IS NULL AND" in sql
    assert sql.endswith("OR trials_1.submitted_by = 'owner')")


async def test_added_gradings_also_follow_the_root_a_replacing_regrade_stands_for() -> (
    None
):
    """A grading of a replaced root shows for the trials, as the root's own would."""
    trial_id = uuid4()
    session = _session()
    session.scalars.return_value = []

    await observability._added_gradings(session, OWNER, [Trial(trial_id=trial_id)])

    sql = _sql(session.scalars.await_args.args[0])
    assert (
        "trials_1.trial_id IN (SELECT trials.trial_id FROM trials "
        f"WHERE trials.trial_id IN ('{trial_id}') "
        "UNION SELECT job_submissions.retry_of_trial_id FROM job_submissions"
    ) in sql


async def test_an_unreadable_run_group_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group the caller cannot read is a 404 before any source row is described."""
    read = AsyncMock(side_effect=RunGroupNotFound("hidden"))
    monkeypatch.setattr(observability, "read_run_group", read)

    with pytest.raises(HTTPException) as refused:
        await observability._run_group_snapshot_sources(_session(), OWNER, uuid4())

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Run unavailable",
    )


async def test_a_readable_run_group_lists_its_six_tables_and_its_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller is authorized first; the sources are the group's six tables."""
    group_id = uuid4()
    read = AsyncMock()
    monkeypatch.setattr(observability, "read_run_group", read)
    session = _session()

    (
        sources,
        job_ids,
        task_ids,
        condition,
    ) = await observability._run_group_snapshot_sources(session, OWNER, group_id)

    read.assert_awaited_once_with(session, group_id, OWNER)
    assert [(table.__tablename__, _sql(rule)) for table, rule in sources] == [
        (name, f"{name}.group_id = '{group_id}'")
        for name in (
            "run_groups",
            "run_group_targets",
            "run_group_tasks",
            "run_group_jobs",
            "run_group_attempt_slots",
            "run_group_attempt_executions",
        )
    ]
    jobs = _sql(job_ids)
    assert f"run_group_attempt_executions.group_id IN ('{group_id}')" in jobs
    assert "job_submissions.grading_purpose = 'additional'" in jobs
    assert _sql(task_ids).startswith(
        "SELECT run_group_tasks.task_id FROM run_group_tasks "
        f"WHERE run_group_tasks.group_id = '{group_id}' "
        "UNION SELECT trials.task_id FROM trials WHERE trials.job_id IN"
    )
    assert _sql(condition).startswith("trials.job_id IN (SELECT group_job_membership")


async def test_an_inaccessible_member_refuses_with_the_callers_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The set is refused whole, saying what the caller says it is."""
    monkeypatch.setattr(
        observability, "_any_inaccessible", AsyncMock(return_value=True)
    )
    members = observability._trial_set_members(frozenset({uuid4()}))

    with pytest.raises(HTTPException) as refused:
        await observability._member_snapshot_sources(
            _session(), OWNER, members, "Nothing here"
        )

    assert (refused.value.status_code, refused.value.detail) == (404, "Nothing here")


async def test_accessible_members_add_no_group_tables_and_select_their_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member set has no group rows; its tasks come from members and gradings."""
    monkeypatch.setattr(
        observability, "_any_inaccessible", AsyncMock(return_value=False)
    )
    trial_id = uuid4()
    members = observability._trial_set_members(frozenset({trial_id}))

    (
        sources,
        job_ids,
        task_ids,
        condition,
    ) = await observability._member_snapshot_sources(
        _session(), OWNER, members, "Nothing here"
    )

    assert sources == []
    assert _sql(job_ids).startswith(
        "SELECT trials.job_id FROM trials WHERE trials.trial_id IN (SELECT "
    )
    assert _sql(task_ids).startswith(
        "SELECT trials.task_id FROM trials WHERE trials.trial_id IN (SELECT "
    )
    assert " OR trials.job_id IN (SELECT job_submissions.job_id" in _sql(condition)
    assert " OR trials.job_id IN (SELECT job_submissions.job_id" in _sql(task_ids)


async def test_the_plain_check_runs_first_and_the_full_one_only_on_the_rest() -> None:
    """Only members the plain check fails reach the shared-run lineage check."""
    low, high = UUID(int=1), UUID(int=2)
    session = _session()
    session.scalars.return_value = [high, low]
    session.scalar.return_value = False
    members = observability._trial_set_members(frozenset({low, high, uuid4()}))

    got = await observability._any_inaccessible(session, OWNER, members)

    assert got is False
    plain = _sql(session.scalars.await_args.args[0])
    statement, values = session.scalar.await_args.args
    full = _sql(statement.params(values))
    assert "run_group_jobs" not in plain
    assert "run_group_jobs" in full
    assert f"unnest(ARRAY['{low}', '{high}'])" in full


def _bound(statement: Any) -> list[Any]:
    """Every value a statement carries itself, arrays flattened."""
    values = statement.compile(dialect=postgresql.dialect()).params.values()
    return [i for v in values for i in (v if isinstance(v, list) else [v])]


@pytest.mark.parametrize("role", list(Role))
async def test_two_readers_of_one_kind_send_the_same_access_statements(
    role: Role,
) -> None:
    """The kept statements carry no reader or trial, each call binds its own, and every
    role is sent the SQL built for it alone."""
    sent: list[tuple[Any, Any, Any]] = []
    calls = []
    for name in ("first-reader", "second-reader"):
        trials = {uuid4(), uuid4()}
        session = _session()
        session.scalars.return_value = [min(trials)]
        session.scalar.return_value = False
        assert await observability.trial_set_readable(
            session, Principal(user_id=name, role=role), frozenset(trials)
        )
        plain, full = session.scalars.await_args.args, session.scalar.await_args.args
        assert plain[1] == {"viewer_id": name, "trial_ids": sorted(trials)}
        assert full[1] == {"viewer_id": name, "trial_ids": [min(trials)]}
        await observability.readable_trial_sets(
            session,
            Principal(user_id=name, role=role),
            {uuid4(): frozenset(trials)},
        )
        hidden = session.scalars.await_args.args
        assert hidden[1] == {"viewer_id": name, "trial_ids": [min(trials)]}
        sent.append((plain[0], full[0], hidden[0]))
        calls += [name, *trials]

    for first, second in zip(*sent, strict=True):
        assert first is second
        assert not set(calls) & set(_bound(first))
    reader = Principal(user_id=name, role=role)
    for statement, alone in (
        (plain, observability._unplain_trials(reader)),
        (full, observability._hidden_trials(reader, True)),
        (hidden, observability._hidden_trials(reader, False)),
    ):
        assert _sql(statement[0].params(statement[1])) == _sql(
            alone.params(trial_ids=statement[1]["trial_ids"])
        )
    ordinary = not reader.is_admin
    assert ("tasks.visibility" in _sql(sent[0][0])) is ordinary
    for lineage in sent[0][1:]:
        assert ("run_group_jobs" in _sql(lineage)) is ordinary


class RuleSession:
    """Answers the two access statements for a viewer who reads *plain* trials without a
    lineage lookup and *shared* ones with it, and keeps how many it was asked."""

    def __init__(self, plain: set[UUID], shared: set[UUID]) -> None:
        """Hold what the viewer reads."""
        self.plain, self.read = plain, plain | shared
        self.asked: list[int] = []
        self.pending = False

    def _ids(self, values: Any) -> list[UUID]:
        """The trial ids a call binds, which are the set its statement judges."""
        ids: list[UUID] = values["trial_ids"]
        self.asked.append(len(ids))
        return ids

    async def scalars(self, _statement: Any, values: Any) -> list[UUID]:
        """What the plain statement leaves, then what the full one cannot read."""
        visible = self.read if self.pending else self.plain
        found = [i for i in self._ids(values) if i not in visible]
        self.pending = bool(found) and not self.pending
        return found

    async def scalar(self, _statement: Any, values: Any) -> bool:
        """Whether the full statement finds one unreadable trial."""
        self.pending = False
        return not self.read.issuperset(self._ids(values))


SETS = {UUID(int=n): frozenset(uuid4() for _ in range(3)) for n in range(1, 9)}
EVERY = {trial for trials in SETS.values() for trial in trials}
#: One private trial in each of sets 1, 3 and 5, which only its submitter reads.
OPEN = EVERY - {min(SETS[UUID(int=n)]) for n in (1, 3, 5)}


@pytest.mark.parametrize(
    ("principal", "plain", "shared", "readable", "statements"),
    [
        (OWNER, EVERY, set(), {1, 2, 3, 4, 5, 6, 7, 8}, 1),
        (Principal(user_id="op", role=Role.ADMIN), OPEN, set(), {2, 4, 6, 7, 8}, 2),
        (
            Principal(user_id="s", role=Role.CONTRIBUTOR),
            set(),
            OPEN,
            {2, 4, 6, 7, 8},
            2,
        ),
        (
            Principal(user_id="p", role=Role.LAB),
            SETS[UUID(int=2)],
            OPEN,
            {2, 4, 6, 7, 8},
            2,
        ),
        (Principal(user_id="w", role=Role.CONTRIBUTOR), set(), set(), set(), 2),
    ],
    ids=["owner", "operator", "share", "published-reader", "withdrawn"],
)
async def test_sets_asked_together_answer_as_each_asked_alone(
    principal: Principal,
    plain: set[UUID],
    shared: set[UUID],
    readable: set[int],
    statements: int,
) -> None:
    """Eight sets take the rule's two statements at most and get the separate answers;
    what comes back is the readable sets' keys, never a trial id."""
    alone: Any = RuleSession(set(plain), set(shared))
    together: Any = RuleSession(set(plain), set(shared))

    separate = {
        key
        for key, trials in SETS.items()
        if await observability.trial_set_readable(alone, principal, trials)
    }
    batched = await observability.readable_trial_sets(together, principal, SETS)

    assert batched == separate == {UUID(int=n) for n in readable}
    assert len(together.asked) == statements


def test_a_trial_set_is_listed_as_one_sorted_row_per_id() -> None:
    """Every requested id becomes a row, in id order, for the authorization join."""
    low, high = UUID(int=1), UUID(int=2)

    members = observability._trial_set_members(frozenset({high, low}))

    assert f"unnest(ARRAY['{low}', '{high}']) AS trial_id" in _sql(
        sa.select(members.c.trial_id)
    )


async def test_a_missing_round_is_unavailable() -> None:
    """A round with no stored row is a 404 whatever its members are."""
    session = _session()
    session.scalar.return_value = None

    with pytest.raises(HTTPException) as refused:
        await observability._round_snapshot_sources(session, OWNER, uuid4())

    assert (refused.value.status_code, refused.value.detail) == (
        404,
        "Round unavailable",
    )


async def test_a_round_authorizes_its_members_and_adds_its_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The round's members are checked as a trial set; its row joins the sources."""
    round_id = uuid4()
    session = _session()
    session.scalar.return_value = round_id
    marker = (Task, sa.true())
    members_of = AsyncMock(
        return_value=(
            [marker],
            sa.select(Trial.job_id),
            sa.select(Trial.task_id),
            sa.true(),
        )
    )
    monkeypatch.setattr(observability, "_member_snapshot_sources", members_of)

    sources, *_ = await observability._round_snapshot_sources(session, OWNER, round_id)

    assert _sql(session.scalar.await_args.args[0]) == (
        "SELECT completed_rounds.round_id FROM completed_rounds "
        f"WHERE completed_rounds.round_id = '{round_id}'"
    )
    assert members_of.await_args is not None
    args = members_of.await_args.args
    assert args[3] == "Round unavailable"
    assert _sql(sa.select(args[2].c.trial_id)) == (
        "SELECT anon_1.trial_id FROM (SELECT unnest(completed_rounds.member_trial_ids) "
        "AS trial_id FROM completed_rounds "
        f"WHERE completed_rounds.round_id = '{round_id}') AS anon_1"
    )
    assert [(model, _sql(rule)) for model, rule in sources] == [
        (Task, "true"),
        (CompletedRound, f"completed_rounds.round_id = '{round_id}'"),
    ]


@pytest.fixture
def builders(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The three source builders and the gate, faked to hand back one marker source."""
    marker_id = uuid4()
    built = (
        [(CompletedRound, sa.literal("built") == "built")],
        sa.select(Trial.job_id),
        sa.select(Trial.task_id),
        Trial.trial_id == marker_id,
    )
    fakes = {name: AsyncMock(return_value=built) for name in SOURCE_BUILDERS}
    for name, fake in fakes.items():
        monkeypatch.setattr(observability, name, fake)
    admit = AsyncMock()
    monkeypatch.setattr(observability, "admit_rows", admit)
    return SimpleNamespace(fakes=fakes, admit=admit, marker_id=marker_id)


@pytest.mark.parametrize(
    ("kind", "target", "builder"),
    [
        ("run_group", uuid4(), "_run_group_snapshot_sources"),
        ("round", uuid4(), "_round_snapshot_sources"),
        ("trial_set", frozenset({uuid4()}), "_member_snapshot_sources"),
    ],
)
async def test_each_target_kind_picks_its_own_source_builder(
    builders: SimpleNamespace, kind: str, target: Any, builder: str
) -> None:
    """Only the builder for the target's kind runs, with that kind's own arguments."""
    session = _session()

    await observability._admit_snapshot(session, OWNER, kind, target)

    for name, fake in builders.fakes.items():
        assert fake.await_count == (name == builder)
    args = builders.fakes[builder].await_args.args
    assert args[:2] == (session, OWNER)
    if isinstance(target, frozenset):
        assert args[3] == "Trials unavailable"
    else:
        assert args[2] == target


async def test_ten_more_tables_are_measured_beside_the_builders_sources(
    builders: SimpleNamespace,
) -> None:
    """The trial rows, their jobs, tasks, rewards and projections are all measured."""
    marker = builders.marker_id
    await observability._admit_snapshot(_session(), OWNER, "round", uuid4())

    (sources,) = builders.admit.await_args.args[1:]
    in_trials = (
        f"IN (SELECT trials.trial_id FROM trials WHERE trials.trial_id = '{marker}')"
    )
    in_jobs = "IN (SELECT trials.job_id FROM trials)"
    assert [(model, _sql(rule)) for model, rule in sources[1:]] == [
        (Trial, f"trials.trial_id = '{marker}'"),
        (JobSubmission, f"job_submissions.job_id {in_jobs}"),
        (Job, f"jobs.job_id {in_jobs}"),
        (JobEnv, f"job_env.job_id {in_jobs}"),
        (JobGatewayRoute, f"job_gateway_routes.job_id {in_jobs}"),
        (DraftRevisionRun, f"draft_revision_runs.job_id {in_jobs}"),
        (Task, "tasks.task_id IN (SELECT trials.task_id FROM trials)"),
        (TrialReward, f"trial_rewards.trial_id {in_trials}"),
        (TrialCriterionResult, f"trial_criterion_results.trial_id {in_trials}"),
        (TrialMetricProjection, f"trial_metric_projections.trial_id {in_trials}"),
    ]
    assert sources[0][0] is CompletedRound


@pytest.mark.parametrize(("size", "refused"), [(2, False), (3, True)])
async def test_a_trial_set_past_the_entry_limit_is_refused_before_any_read(
    builders: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    refused: bool,
) -> None:
    """Exactly the limit is measured; one more is a 413 with no builder run."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 2)
    target = frozenset(uuid4() for _ in range(size))

    if refused:
        with pytest.raises(HTTPException) as over:
            await observability._admit_snapshot(_session(), OWNER, "trial_set", target)
        assert (over.value.status_code, over.value.detail) == (413, TOO_BIG)
        assert builders.fakes["_member_snapshot_sources"].await_count == 0
    else:
        await observability._admit_snapshot(_session(), OWNER, "trial_set", target)
        builders.admit.assert_awaited_once()


def test_a_trial_list_exactly_at_the_limit_is_kept_as_a_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit counts the list, so a list of three at limit three is let through."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 3)
    first, second = uuid4(), uuid4()

    assert observability.trial_set([first, first, second]) == frozenset({first, second})


def _totals(entries: int, encoded_bytes: int) -> AsyncMock:
    """A session whose one totals row reports these entry and byte counts."""
    session = _session()
    session.execute.return_value = MagicMock(
        one=MagicMock(return_value=(entries, encoded_bytes))
    )
    return session


async def test_each_source_is_counted_in_sql_without_merging_equal_rows() -> None:
    """One select per source, joined by UNION ALL so equal counts are not collapsed."""
    first, second = uuid4(), uuid4()
    session = _totals(0, 0)

    await observability.admit_rows(
        session,
        [(Trial, Trial.trial_id == first), (Job, Job.job_id == second)],
    )

    sql = _sql(session.execute.await_args.args[0])
    assert sql.count(" UNION ALL ") == 1
    assert (
        "coalesce(sum(octet_length(CAST(row_to_json(trials) AS TEXT))), 0) "
        f"AS encoded_bytes FROM trials WHERE trials.trial_id = '{first}'"
    ) in sql
    assert f"FROM jobs WHERE jobs.job_id = '{second}'" in sql


@pytest.mark.parametrize(
    ("entries", "encoded_bytes", "refused"),
    [(5, 100, False), (6, 0, True), (0, 101, True)],
)
async def test_a_read_over_either_limit_is_refused_and_one_at_both_passes(
    monkeypatch: pytest.MonkeyPatch, entries: int, encoded_bytes: int, refused: bool
) -> None:
    """Five entries and 100 bytes pass; one more of either is a 413."""
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 5)
    monkeypatch.setattr(observability, "MAX_SNAPSHOT_BYTES", 100)
    session = _totals(entries, encoded_bytes)
    sources = [(Trial, Trial.trial_id == UUID(int=1))]

    if refused:
        with pytest.raises(HTTPException) as over:
            await observability.admit_rows(session, sources)
        assert (over.value.status_code, over.value.detail) == (413, TOO_BIG)
    else:
        await observability.admit_rows(session, sources)
