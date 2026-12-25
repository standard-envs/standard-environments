"""An authored revision must be exercised before it enters review."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from selected_reads_support import selected_rows
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionRun,
    Job,
    JobSubmission,
    Trial,
    TrialTeamMember,
)
from ge_api.schemas import JobSubmitRequest
from ge_api.services import authored_runs
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.team_evidence import (
    PlannedSeatSpec,
    _worked,
    merge_team_member_evidence,
    parse_team_evidence,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import AuthoredRunStatus
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


async def _job(
    session,
    revision: DraftRevision,
    *,
    status: RunStatus,
    submitted_by: str = OWNER.user_id,
    successful_trial: bool = False,
    model_name: str = "openai/gpt-5.6-terra",
) -> JobSubmission:
    job = JobSubmission(
        kind="harbor_run",
        submitted_by=submitted_by,
        status=status,
        harbor_job_config={},
    )
    session.add(job)
    await session.flush()
    session.add_all(
        [
            Job(job_id=job.job_id, harbor_payload={}),
            DraftRevisionRun(
                job_id=job.job_id,
                revision_id=revision.revision_id,
                digest=revision.harbor_digest,
            ),
        ]
    )
    if successful_trial:
        session.add(
            Trial(
                trial_id=uuid4(),
                job_id=job.job_id,
                trial_name="authored-revision-smoke",
                task_name="authoring/revision-smoke",
                task_digest=revision.harbor_digest,
                agent_name="codex",
                model_name=model_name,
                submitted_by=submitted_by,
                credential_source=CredentialSource.UNKNOWN,
                finished_at=datetime.now(UTC),
                harbor_payload={},
            )
        )
    await session.flush()
    return job


def test_job_request_accepts_exactly_one_task_or_draft_revision_subject() -> None:
    draft_id, revision_id = uuid4(), uuid4()

    request = JobSubmitRequest(
        draft_id=draft_id,
        expected_revision_id=revision_id,
        agents=["codex"],
    )

    assert request.task_id is None
    assert request.draft_id == draft_id
    with pytest.raises(ValidationError):
        JobSubmitRequest(agents=["codex"])
    with pytest.raises(ValidationError):
        JobSubmitRequest(
            task_id=uuid4(),
            draft_id=draft_id,
            expected_revision_id=revision_id,
            agents=["codex"],
        )


def _ran(status: RunStatus, minute: int, worked: bool = False) -> tuple:
    """One run as the queries read it: its status, a worked trial, when it ended."""
    return (
        status,
        worked,
        datetime(2026, 12, 24, 19, tzinfo=UTC) + timedelta(minutes=minute),
    )


def _session(revision: SimpleNamespace, *results: list) -> AsyncMock:
    """A session that holds *revision* and answers each query with the next result."""
    session = AsyncMock()
    session.get.return_value = revision
    session.execute.side_effect = [
        SimpleNamespace(all=lambda rows=rows: rows) for rows in results
    ]
    return session


def _task(revision: SimpleNamespace) -> SimpleNamespace:
    """A contributed task made from *revision*."""
    return SimpleNamespace(
        task_id=uuid4(),
        digest=revision.harbor_digest,
        contributor_id=OWNER.user_id,
        provenance=TaskProvenance.CONTRIBUTED,
        forked_from_digest=None,
        source_draft_revision_id=revision.revision_id,
    )


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        (
            [
                _ran(RunStatus.FAILED, 0),
                _ran(RunStatus.CANCELLED, 55),
                _ran(RunStatus.CANCELLED, 75),
            ],
            "cancelled",
        ),
        ([_ran(RunStatus.CANCELLED, 10), _ran(RunStatus.FAILED, 20)], "failed"),
        ([_ran(RunStatus.CANCELLED, 20), _ran(RunStatus.FAILED, 10)], "cancelled"),
        ([_ran(RunStatus.CANCELLED, 10), _ran(RunStatus.FAILED, 10)], "failed"),
        ([_ran(RunStatus.FAILED, 10), _ran(RunStatus.CANCELLED, 10)], "failed"),
        ([_ran(RunStatus.CANCELLED, 10), _ran(RunStatus.CANCELLED, 10)], "cancelled"),
        (
            [
                _ran(RunStatus.SUCCEEDED, 0, worked=True),
                _ran(RunStatus.CANCELLED, 10),
            ],
            "completed",
        ),
        ([_ran(RunStatus.CANCELLED, 10), _ran(RunStatus.RUNNING, 0)], "running"),
        ([_ran(RunStatus.SUCCEEDED, 0)], "failed"),
        ([], "not_run"),
    ],
)
def test_the_run_that_ended_last_says_why_none_counts(
    runs: list, expected: str
) -> None:
    """One success wins, then a run still going, else the run that ended last."""
    assert authored_runs._run_status(runs).value == expected


async def test_a_team_trial_counts_in_both_queries() -> None:
    """A team's trial names no model itself, after a draft's run or a task's."""
    revision = SimpleNamespace(revision_id=uuid4(), harbor_digest="sha256:d")
    session = _session(revision, [], [])

    await authored_runs.authored_task_run_status(session, _task(revision))

    assert session.execute.await_count == 2
    for call in session.execute.await_args_list:
        query = call.args[0].compile(dialect=postgresql.dialect())
        assert "length(trim(trials.model_name)) >" in str(query)
        assert "OR trials.agent_name = " in str(query)
        assert TEAM_HARNESS in query.params.values()


async def test_a_start_sh_run_counts_by_its_job_once_an_agent_ran() -> None:
    """Its trial keeps the launcher's digest, and one with no seat that worked, such
    as a preflight's, neither passes the task nor reads as a failed run of it."""
    revision = SimpleNamespace(revision_id=uuid4(), harbor_digest="sha256:d")
    session = _session(revision, [], [])

    await authored_runs.authored_task_run_status(session, _task(revision))

    drafted, ran = [
        " ".join(
            str(
                call.args[0].compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            ).split()
        )
        for call in session.execute.await_args_list
    ]
    launched = "(job_submissions.harbor_job_config ? 'start_sh')"
    agent_ran = (
        "EXISTS (SELECT * FROM trial_team_members "
        "WHERE trial_team_members.trial_id = trials.trial_id AND "
        "(trial_team_members.lifecycle_status "
        "NOT IN ('startup_failed', 'unassigned')) AND "
        "trial_team_members.observed_cli IS DISTINCT FROM 'script' AND "
        "trial_team_members.assigned IS DISTINCT FROM false AND "
        "(trial_team_members.planned_cli IS NULL OR "
        "trial_team_members.lifecycle_status != 'unknown' OR "
        "trial_team_members.assigned IS NOT NULL OR "
        "trial_team_members.observed_cli IS NOT NULL OR "
        "trial_team_members.observed_model IS NOT NULL OR "
        "trial_team_members.observed_reasoning IS NOT NULL))"
    )
    assert (
        f"CASE WHEN {launched} THEN {agent_ran} "
        "ELSE trials.task_digest = 'sha256:d' END" in ran
    )
    assert (
        f"NOT ({launched} AND job_submissions.status = 'succeeded' AND NOT "
        "(EXISTS (SELECT * FROM trials WHERE trials.job_id = job_submissions.job_id "
        f"AND ({agent_ran}))))" in ran
    )
    assert "start_sh" not in drafted


@pytest.mark.parametrize(
    ("record", "worked", "counts"),
    [
        ({"cli": "claude", "exit": 0}, True, True),
        ({}, True, True),
        ({"cli": "claude", "exit": 1}, True, True),
        ({"cli": "script", "exit": 0}, False, False),
        ({"cli": "claude", "assigned": False}, False, False),
        ({"cli": "claude", "startup_error": "no key"}, False, False),
        ({"cli": "claude", "status": "unassigned"}, False, False),
        ({"cli": "claude", "exit": "not_started"}, False, True),
        ({"cli": "claude", "exit": "not_installed"}, False, True),
    ],
    ids=[
        "completed",
        "unknown-with-nulls",
        "errored",
        "script",
        "never-assigned",
        "startup-failed",
        "unassigned",
        "not-started-has-no-column",
        "not-installed-has-no-column",
    ],
)
def test_a_stored_seat_counts_by_the_rule_its_parser_uses(
    record: dict[str, object], worked: bool, counts: bool
) -> None:
    """The query reads `_worked` off the row ingest stores; no column holds an exit."""
    result = {"agent_result": {"metadata": {"team": {"seats": {"agent1": record}}}}}
    (seat,) = parse_team_evidence(None, result).members
    trial = Trial(trial_id=uuid4())
    stored = TrialTeamMember(
        trial_id=trial.trial_id,
        seat_name=seat.seat_name,
        lifecycle_status=seat.lifecycle_status,
        observed_cli=seat.observed_cli,
        assigned=seat.assigned,
    )
    read = sa.select(Trial).where(authored_runs._agent_ran())

    assert _worked({}, record, seat.lifecycle_status) is worked
    assert bool(selected_rows(read, [trial, stored])) is counts
    assert not selected_rows(read, [trial])


@pytest.mark.parametrize(
    ("seats", "ran"),
    [
        ({}, False),
        ({"agent1": {"cli": "codex"}}, True),
        ({"agent1": {"steps": 3}}, True),
    ],
    ids=["preflight", "named-its-cli", "took-steps"],
)
def test_an_agent_known_only_from_its_plan_did_not_work(
    seats: dict[str, object], ran: bool
) -> None:
    """A passed preflight stores the agents its version plans, and none of them ran."""
    result = {"agent_result": {"metadata": {"team": {"seats": seats}}}}
    planned = {"agent1": PlannedSeatSpec(cli="codex", reasoning="high")}
    (seat,) = merge_team_member_evidence(
        (), planned_seats=planned, result_payload=result
    )
    trial = Trial(trial_id=uuid4())
    stored = TrialTeamMember(
        trial_id=trial.trial_id,
        seat_name=seat.seat_name,
        lifecycle_status=seat.lifecycle_status,
        planned_cli=seat.planned_cli,
        observed_cli=seat.observed_cli,
        assigned=seat.assigned,
    )
    read = sa.select(Trial).where(authored_runs._agent_ran())

    assert bool(selected_rows(read, [trial, stored])) is ran


@pytest.mark.parametrize(
    ("draft_minute", "task_minute", "expected"),
    [(10, 20, AuthoredRunStatus.CANCELLED), (20, 10, AuthoredRunStatus.FAILED)],
)
async def test_a_draft_run_and_a_task_run_are_weighed_by_when_they_ended(
    draft_minute: int, task_minute: int, expected: AuthoredRunStatus
) -> None:
    """The two queries' runs are one history, so the later end speaks."""
    revision = SimpleNamespace(revision_id=uuid4(), harbor_digest="sha256:d")
    session = _session(
        revision,
        [(revision.revision_id, *_ran(RunStatus.FAILED, draft_minute))],
        [_ran(RunStatus.CANCELLED, task_minute)],
    )

    status = await authored_runs.authored_task_run_status(session, _task(revision))

    assert status is expected
