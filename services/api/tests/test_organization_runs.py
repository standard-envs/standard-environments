"""Which runs and run groups a shared organization's members read of each other's."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, RunGroup, Trial
from ge_api.routers.jobs import _readable_job
from ge_api.services.benchmark_access import benchmark_evaluation_access
from ge_api.services.run_group_keys import group_keys
from ge_api.services.run_group_visibility import (
    _hidden_shared_group_ids,
    group_list_visibility,
    trial_data_visible_to_group_list,
)
from ge_api.services.run_groups import _evidence_readable_groups
from ge_api.services.run_list_rows import _part_of
from ge_api.services.run_visibility import job_visible_to, run_audience_keys
from ge_api.services.trial_keys import trial_keys
from ge_api.services.trial_stream import _may_read_job_stream
from ge_api.services.visibility import trial_readable_to
from ge_core.ports.identity import Principal, Role

MEMBER = Principal(user_id="member-1", role=Role.CONTRIBUTOR)
OPERATOR = Principal(user_id="operator-1", role=Role.ADMIN)

#: The organizations that open anything to `MEMBER`: shared ones it is in now.
OWN = (
    "(SELECT organization_members.organization_id FROM organization_members "
    "WHERE organization_members.user_id = 'member-1' "
    "AND (EXISTS (SELECT * FROM organizations "
    "WHERE organizations.organization_id = organization_members.organization_id "
    "AND organizations.kind = 'shared')))"
)


def _sql(statement: Any) -> str:
    """The Postgres text of *statement* on one line, values inlined."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _runs(principal: Principal | None) -> str:
    """The runs *principal* lists."""
    return _sql(sa.select(JobSubmission.job_id).where(job_visible_to(principal)))


def _trials(principal: Principal | None) -> str:
    """The trials *principal* reads."""
    return _sql(sa.select(Trial.trial_id).where(trial_readable_to(principal)))


def _stored(_principal: Principal | None = None) -> str:
    """The keys stored with every run."""
    return _sql(sa.select(run_audience_keys()))


#: Every way a run is opened: two live reads and the keys stored for Zero.
READS: dict[str, Callable[[Principal | None], str]] = {
    "runs": _runs,
    "trials": _trials,
    "stored": _stored,
}

#: What a run must be for the members of the organization it is seen in.
OPEN_RUN = (
    "job_submissions.kind = 'harbor_run'",
    # It and the run a regrade shows are each of the organization's own task, or of one
    # every account reads.
    "NOT (EXISTS (SELECT * FROM job_submissions AS shown WHERE shown.job_id IN "
    "(job_submissions.job_id, job_submissions.source_agent_job_id) "
    "AND NOT (EXISTS (SELECT * FROM tasks WHERE tasks.task_id = shown.task_id AND "
    "(tasks.organization_id = filed.organization_id "
    "OR tasks.visibility = 'benchmark' OR tasks.visibility = 'listed' "
    "AND tasks.state = 'accepted' OR ",
    "tasks.generated_origin IS DISTINCT FROM 'unapproved'",
    # Neither a draft nor a regrade of one.
    "NOT (EXISTS (SELECT * FROM draft_revision_runs "
    "WHERE draft_revision_runs.job_id = job_submissions.job_id))",
    "NOT (EXISTS (SELECT * FROM draft_revision_runs "
    "WHERE draft_revision_runs.job_id = job_submissions.source_agent_job_id))",
)


@pytest.mark.parametrize("read", READS)
def test_a_teammates_run_opens_by_one_rule_live_and_stored(read: str) -> None:
    """Each read of a run asks the same of it, so what REST opens Zero opens too."""
    rule = READS[read](MEMBER).split("AS filed", 1)[1]
    for term in OPEN_RUN:
        assert term in rule


def _filed(read: str) -> tuple[str, str]:
    """The two ways *read* files a run under an organization: by its group's, and for a
    run in no group by its own."""
    rule = READS[read](MEMBER).split("AS filed", 1)[0]
    grouped, alone = rule.rsplit(" UNION ALL ", 1)
    return grouped[grouped.rindex("SELECT group_runs.job_id") :], alone


@pytest.mark.parametrize("read", READS)
def test_a_retry_made_after_its_launcher_left_stays_with_the_group(read: str) -> None:
    """A group's run, its retry and a regrade that replaces its grade go by the group's
    organization, whichever organization each was billed to."""
    grouped, _alone = _filed(read)

    assert grouped.startswith(
        "SELECT group_runs.job_id AS job_id, "
        "run_groups.organization_id AS organization_id FROM "
    )
    assert "job_submissions.organization_id" not in grouped
    for held in ("run_group_jobs", "run_group_attempt_executions"):
        assert f"SELECT {held}.group_id AS group_id" in grouped
    assert (
        "ON trials.trial_id = job_submissions.retry_of_trial_id "
        "WHERE job_submissions.grading_purpose = 'replace') AS replacing "
        "ON replacing.graded_job_id = group_job_membership.job_id" in grouped
    )
    assert grouped.endswith(" WHERE run_groups.owner_only IS false")


@pytest.mark.parametrize("read", READS)
def test_a_run_in_a_group_launched_before_joining_stays_private(read: str) -> None:
    """A run goes by the organization it was billed to only outside every group, so a
    retry billed to the organization opens nothing of an earlier group."""
    _grouped, alone = _filed(read)

    assert alone.startswith(
        "SELECT job_submissions.job_id AS job_id, "
        "job_submissions.organization_id AS organization_id FROM job_submissions "
    )
    # Its own run, and the run whose grade it replaces.
    assert (
        "ON trials.trial_id = job_submissions.retry_of_trial_id "
        "AND job_submissions.grading_purpose = 'replace' WHERE " in alone
    )
    for job_id in ("job_submissions.job_id", "trials.job_id"):
        for held in ("run_group_jobs", "run_group_attempt_executions"):
            assert (
                f"NOT (EXISTS (SELECT * FROM {held} WHERE {held}.job_id = {job_id}))"
                in alone
            )


@pytest.mark.parametrize("read", ["runs", "trials"])
def test_a_run_opens_to_members_of_a_shared_organization_alone(read: str) -> None:
    """A live read asks for a shared organization the account is in now; a visitor and
    an operator, who reads every run already, are asked for none."""
    grouped, alone = _filed(read)

    assert f"run_groups.organization_id IN {OWN}" in grouped
    assert f"job_submissions.organization_id IN {OWN}" in alone
    for principal in (None, OPERATOR):
        assert "organization_members" not in READS[read](principal)


def test_a_stored_run_is_keyed_to_a_shared_organization_alone() -> None:
    """The key Zero compares is never a personal or internal organization's."""
    grouped, alone = _filed("stored")

    for filed, column in ((grouped, "run_groups"), (alone, "job_submissions")):
        assert (
            f"organizations.organization_id = {column}.organization_id "
            "AND organizations.kind = 'shared'" in filed
        )


def test_a_members_key_is_stored_only_for_a_run_with_no_private_evidence() -> None:
    """An owner-only run gets no member key, however its group is filed."""
    kept = _stored().split(" AS team ON team.job_id = job_submissions.job_id ", 1)[1]

    assert kept.startswith(
        "WHERE coalesce("
        "coalesce(CAST((job_submissions.harbor_job_config ->> 'owner_only') "
        "AS BOOLEAN), false) OR "
        "coalesce(CAST((job_submissions.harbor_job_config['skill_overlay'] "
        "->> 'owner_only') AS BOOLEAN), false), false) IS false)"
    )


def test_a_members_key_opens_the_runs_trials_as_a_share_does() -> None:
    """A run's member key unlocks the part a share does, and its trials take it."""
    assert _part_of(f"org_member:{uuid4()}") == "share_part"
    assert "key LIKE 'org/_member:' || '%%' ESCAPE '/'" in _sql(trial_keys())


def _live_groups(principal: Principal = MEMBER) -> str:
    """The groups *principal* lists."""
    return _sql(sa.select(RunGroup.group_id).where(*group_list_visibility(principal)))


def _stored_groups() -> str:
    """The groups stored with their organization's member key."""
    return _sql(group_keys()).split("'org_member:'", 1)[1]


#: What a group must be for the members of its organization.
OPEN_GROUP = (
    # Its benchmark, when it has one, is public or the organization's own, and live.
    "run_groups.custom_benchmark_id IS NULL OR (EXISTS (SELECT * "
    "FROM custom_benchmarks "
    "WHERE custom_benchmarks.benchmark_id = run_groups.custom_benchmark_id "
    "AND (custom_benchmarks.visibility = 'public' "
    "AND custom_benchmarks.archived_at IS NULL "
    "AND custom_benchmarks.deletion_started_at IS NULL "
    "OR custom_benchmarks.organization_id = run_groups.organization_id "
    "AND custom_benchmarks.archived_at IS NULL "
    "AND custom_benchmarks.deletion_started_at IS NULL)",
    # Not owner-only, and no slot of it ran a draft.
    "NOT (run_groups.owner_only IS true OR (EXISTS (SELECT 1 "
    "FROM run_group_task_revisions "
    "WHERE run_group_task_revisions.group_id = run_groups.group_id)))",
    # No task and no run in it is closed to them.
    "NOT (EXISTS (SELECT 1 FROM run_group_tasks "
    "WHERE run_group_tasks.group_id = run_groups.group_id "
    "AND NOT (EXISTS (SELECT * FROM tasks "
    "WHERE tasks.task_id = run_group_tasks.task_id "
    "AND (tasks.organization_id = run_groups.organization_id OR ",
    "AS group_runs JOIN job_submissions "
    "ON job_submissions.job_id = group_runs.job_id "
    "WHERE NOT (job_submissions.kind = 'harbor_run' AND NOT (EXISTS (SELECT * "
    "FROM job_submissions AS shown WHERE shown.job_id IN "
    "(job_submissions.job_id, job_submissions.source_agent_job_id) "
    "AND NOT (EXISTS (SELECT * FROM tasks WHERE tasks.task_id = shown.task_id "
    "AND (tasks.organization_id = run_groups.organization_id OR ",
    # Each group asks after its own runs, rather than joining every group's.
    "FROM run_group_jobs "
    "WHERE run_group_jobs.group_id IN (SELECT run_groups.group_id) UNION ",
    "WHERE run_group_attempt_executions.group_id IN (SELECT run_groups.group_id))",
)


@pytest.mark.parametrize("groups", [_live_groups, _stored_groups])
def test_a_teammates_group_opens_by_one_rule_live_and_stored(
    groups: Callable[[], str],
) -> None:
    """Both reads of a group ask the same of it, so one closed run closes it in each."""
    rule = groups()
    for term in OPEN_GROUP:
        assert term in rule


def test_a_group_opens_to_members_of_a_shared_organization_alone() -> None:
    """A group opens by a shared organization it is filed under, live and stored, and
    an operator is asked for none."""
    assert f"run_groups.organization_id IN {OWN} AND " in _live_groups()
    assert "organization_members" not in _live_groups(OPERATOR)
    assert (
        "organizations.organization_id = run_groups.organization_id "
        "AND organizations.kind = 'shared'" in _stored_groups()
    )


def test_an_owners_board_counts_the_groups_their_organization_opens() -> None:
    """What an account's own benchmark counts follows the same group rule."""
    counted = _sql(
        sa.select(RunGroup.group_id).where(benchmark_evaluation_access(MEMBER))
    )

    assert f"run_groups.organization_id IN {OWN} AND " in counted


async def test_a_group_page_opens_by_the_same_rule() -> None:
    """A group someone else launched opens on the rule's answer, and only that group."""
    opened, closed = (
        RunGroup(group_id=uuid4(), owner_only=False, submitted_by="teammate")
        for _ in range(2)
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=[opened.group_id]))

    readable = await _evidence_readable_groups(
        cast(Any, session), [opened, closed], MEMBER
    )

    assert list(readable) == [opened.group_id]
    assert f"run_groups.organization_id IN {OWN} AND " in _sql(
        session.scalars.await_args.args[0]
    )


async def _withheld(
    listed: bool, group: RunGroup, *answers: list[UUID]
) -> tuple[bool, list[str]]:
    """Whether a purged run withholds the row all readers share, on a list or alone;
    *answers* are what the reads made for that return, whose text comes back too."""
    unreadable: list[list[UUID]] = [[]] if listed else []
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=False),
        scalars=AsyncMock(side_effect=[*unreadable, *answers]),
    )
    asked = cast(Any, session)
    if listed:
        withheld = group.group_id in await _hidden_shared_group_ids(asked, (group,))
    else:
        withheld = not await trial_data_visible_to_group_list(asked, group)
    reads = [_sql(call.args[0]) for call in session.scalars.await_args_list]
    return withheld, reads[len(unreadable) :]


def _dataset_group() -> RunGroup:
    """A group anyone its organization opens it to may read."""
    return RunGroup(
        group_id=uuid4(), owner_only=False, submitted_by="owner", dataset_id=uuid4()
    )


@pytest.mark.parametrize("listed", [False, True])
async def test_a_purged_run_blanks_the_row_members_share_of_a_dataset_group(
    listed: bool,
) -> None:
    """Members get a dataset group's one stored row and read no purged run, so one
    withholds its scores, on the group's own read and on a list."""
    group = _dataset_group()

    withheld, (purged, opened) = await _withheld(
        listed, group, [group.group_id], [group.group_id]
    )

    assert withheld
    assert "job_submissions.job_id = run_group_attempt_executions.job_id" in purged
    assert "job_submissions.purged_at IS NOT NULL" in purged
    assert "organizations.organization_id = run_groups.organization_id" in opened
    assert "organizations.kind = 'shared'" in opened
    assert "run_group_tasks.group_id = run_groups.group_id" in opened
    for read in (purged, opened):
        assert str(group.group_id) in read


@pytest.mark.parametrize("listed", [False, True])
async def test_a_group_with_no_purged_run_is_not_asked_who_opens_it(
    listed: bool,
) -> None:
    """Every refresh of every group asks this, and almost none holds a purged run."""
    withheld, reads = await _withheld(listed, _dataset_group(), [])

    assert not withheld
    (purged,) = reads
    assert "organizations" not in purged


@pytest.mark.parametrize("listed", [False, True])
async def test_a_purged_run_members_cannot_reach_withholds_nothing(
    listed: bool,
) -> None:
    """A personal group, or one closed to members, has no reader the rule is for."""
    group = _dataset_group()

    withheld, _ = await _withheld(listed, group, [group.group_id], [])

    assert not withheld


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize(
    "group",
    [
        RunGroup(group_id=uuid4(), owner_only=False, custom_benchmark_id=uuid4()),
        RunGroup(group_id=uuid4(), owner_only=True, dataset_id=uuid4()),
    ],
    ids=["custom benchmark", "owner only"],
)
async def test_only_a_shared_dataset_group_is_asked_for_a_purged_run(
    listed: bool, group: RunGroup
) -> None:
    """A benchmark's audience already reads no purged run; an owner's has one reader."""
    assert await _withheld(listed, group) == (False, [])


async def test_a_readers_own_view_of_a_purged_run_is_unchanged() -> None:
    """The rule is for the shared row: one reader is asked only what they can open."""
    session = SimpleNamespace(scalar=AsyncMock(return_value=False), scalars=AsyncMock())

    assert await trial_data_visible_to_group_list(
        cast(Any, session), _dataset_group(), principal=MEMBER
    )

    session.scalars.assert_not_awaited()


async def _opened_run(session: Any, job: JobSubmission) -> bool:
    """Whether `GET /jobs/{id}` and the routes that share its check open *job*."""
    try:
        return await _readable_job(session, MEMBER, job.job_id) is job
    except HTTPException as refusal:
        assert refusal.status_code == 404
        return False


async def _opened_transcript(session: Any, job: JobSubmission) -> bool:
    """Whether *job*'s live transcript opens."""
    session.scalar.side_effect = [None, None, None, session.scalar.return_value]
    return (await _may_read_job_stream(session, MEMBER, job, None, "trial"))[0]


@pytest.mark.parametrize("opened", [_opened_run, _opened_transcript])
@pytest.mark.parametrize("answer", [True, None])
async def test_a_teammates_run_page_opens_by_the_same_rule(
    opened: Callable[[Any, JobSubmission], Awaitable[bool]], answer: bool | None
) -> None:
    """A run someone else submitted opens on the rule's answer for that one run."""
    job = JobSubmission(
        job_id=uuid4(), submitted_by="teammate", task_id=uuid4(), harbor_job_config={}
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=job), scalar=AsyncMock(return_value=answer)
    )

    assert await opened(session, job) is bool(answer)

    asked = _sql(session.scalar.await_args_list[-1].args[0])
    assert f"run_groups.organization_id IN {OWN}" in asked
    assert asked.count(f".job_id IN ('{job.job_id}')") >= 3


_VERSIONS = Path(__file__).parents[1] / "migrations/versions"


def _executed(migration: str, direction: str, monkeypatch: Any) -> list[str]:
    """Every statement *migration* runs in *direction*, in order."""
    operations = Mock()
    # Patched before the load, so a revision it reuses runs against the same one.
    monkeypatch.setattr("alembic.op", operations)
    run_path(str(_VERSIONS / migration))[direction]()
    return [call.args[0] for call in operations.execute.call_args_list]


def test_a_membership_change_queues_the_families_its_organization_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joining or leaving keeps the earlier queueing and adds each family the
    organization ran, by a run of its own or a slot of its groups."""
    executed = _executed("20261208_organization_runs.py", "upgrade", monkeypatch)
    earlier = _executed("20261208_member_access_keys.py", "upgrade", monkeypatch)
    triggers = [sql for sql in executed if "CREATE TRIGGER score_refresh_" in sql]
    before = [sql for sql in earlier if "CREATE TRIGGER score_refresh_" in sql]

    assert len(triggers) == len(before) == 3
    shared = (
        " UNION SELECT t.org, t.name, NULL::uuid FROM changed c"
        " JOIN organizations o ON o.organization_id = c.organization_id"
        " AND o.kind = ''shared''"
    )
    added = (
        f"{shared} JOIN job_submissions j ON j.organization_id = c.organization_id"
        " JOIN tasks t ON t.task_id = j.task_id"
        f"{shared} JOIN run_groups g ON g.organization_id = c.organization_id"
        " JOIN run_group_tasks m ON m.group_id = g.group_id"
        " JOIN tasks t ON t.task_id = m.task_id"
    )
    assert [sql.replace(added, "") for sql in triggers] == before
    assert all(added in sql for sql in triggers)


def test_leaving_wakes_the_accounts_open_transcripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal names the account to every stream, which then rechecks its reader."""
    function, trigger = (
        sql
        for sql in _executed("20261208_organization_runs.py", "upgrade", monkeypatch)
        if "task_qa_auth" in sql
    )

    assert "pg_notify('ge_task_qa_commands', 'user:' || OLD.user_id)" in function
    assert (
        "AFTER DELETE OR UPDATE OF organization_id, user_id ON organization_members"
        in trigger
    )


def _benchmark_asks(executed: list[str]) -> list[str]:
    """The statements that say which groups a benchmark's change rewrites."""
    name = "FUNCTION run_group_ask_update_custom_benchmarks()"
    return [sql.strip() for sql in executed if f"{name} RETURNS" in sql]


def test_a_benchmark_change_rewrites_groups_whose_runs_have_no_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unpublishing can close a task a group only waits to run, so the group's keys are
    rewritten by its runs, beside those the earlier revision found by their trials."""
    executed = _executed("20261208_organization_runs.py", "upgrade", monkeypatch)
    earlier = _executed(
        "20261127_run_group_trial_visibility.py", "upgrade", monkeypatch
    )
    (asked,), (before,) = _benchmark_asks(executed), _benchmark_asks(earlier)
    added = """UNION
SELECT e.group_id FROM custom_benchmark_tasks member
JOIN job_submissions run ON run.task_id = member.task_id
JOIN run_group_attempt_executions e ON e.job_id = run.job_id
WHERE member.benchmark_id = r.benchmark_id
"""
    regraded = REGRADED.format(
        "SELECT m.task_id FROM custom_benchmark_tasks m"
        " WHERE m.benchmark_id = r.benchmark_id"
    )

    assert asked.count(added) == asked.count(regraded) == 1
    kept = asked.replace(added, "").replace(regraded, "")
    assert kept == before.replace("CREATE", "CREATE OR REPLACE", 1)


#: The groups whose runs a replacing regrade grades, by the regrade's task alone: it
#: can close its group to members before it has a trial.
REGRADED = """UNION
SELECT e.group_id FROM job_submissions regrade
JOIN trials graded ON graded.trial_id = regrade.retry_of_trial_id
JOIN run_group_attempt_executions e ON e.job_id = graded.job_id
WHERE regrade.grading_purpose = 'replace' AND regrade.task_id IN ({})
"""


def _task_asks(executed: list[str]) -> list[str]:
    """The statements that say which groups a task's change rewrites."""
    return [sql for sql in executed if "FUNCTION ask_run_groups_for_" in sql]


def test_a_task_change_rewrites_groups_whose_regrade_has_no_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing a task, or the parent of a returned fork, finds the groups whose regrade
    runs it, beside those the earlier revision found."""
    executed = _executed("20261208_organization_runs.py", "upgrade", monkeypatch)
    earlier = _executed(
        "20261128_trialless_group_visibility_asks.py", "upgrade", monkeypatch
    )
    asks, before = _task_asks(executed), _task_asks(earlier)
    added = [
        REGRADED.format(
            f"SELECT {task} UNION ALL SELECT f.fork_task_id"
            f" FROM task_run_returns f WHERE f.parent_task_id = {task}"
        )
        for task in ("task_key", "target.task_key", "target.task_key")
    ]

    assert [sql.count(new) for sql, new in zip(asks, added, strict=True)] == [1, 1, 1]
    kept = [sql.replace(new, "") for sql, new in zip(asks, added, strict=True)]
    assert kept == before


def test_the_downgrade_restores_the_earlier_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wake goes trigger first, and the queueing and asks are the earlier ones."""
    undone = _executed("20261208_organization_runs.py", "downgrade", monkeypatch)
    tasks = _executed(
        "20261128_trialless_group_visibility_asks.py", "upgrade", monkeypatch
    )
    assert undone[-3:] == _task_asks(tasks)
    del undone[-3:]
    asks = _executed("20261127_run_group_trial_visibility.py", "upgrade", monkeypatch)
    assert undone.pop().strip() == _benchmark_asks(asks)[0].replace(
        "CREATE", "CREATE OR REPLACE", 1
    )
    earlier = _executed("20261208_member_access_keys.py", "upgrade", monkeypatch)

    assert undone[:2] == [
        "DROP TRIGGER task_qa_auth_write ON organization_members",
        "DROP FUNCTION task_qa_auth_organization_members()",
    ]
    assert undone[2::2] == [
        f"DROP TRIGGER score_refresh_{event} ON organization_members"
        for event in ("insert", "delete", "update")
    ]
    assert undone[3::2] == [
        sql for sql in earlier if "CREATE TRIGGER score_refresh_" in sql
    ]
