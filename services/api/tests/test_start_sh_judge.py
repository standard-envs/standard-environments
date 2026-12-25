"""The judge of a run of a package's own `start.sh`, kept in the run's `.env` picks."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobEnv, JobSubmission
from ge_api.schemas import StartShLaunchRequest
from ge_api.services import jobs
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)

JOB, LOGIN = UUID(int=2), UUID(int=7)
JUDGE = {
    "REWARDKIT_JUDGE": {"value": "claude-code"},
    "REWARDKIT_MODEL": {"value": "claude-opus-5-5"},
    "CLAUDE_CODE_MODEL_EFFORT": {"value": "medium"},
}
JUDGE_LOGIN = {"JUDGE_ENV_ANTHROPIC_API_KEY": {"credential": str(LOGIN)}}


def _launch(env: dict) -> dict:
    """The `start_sh` block a launch stores for *env*."""
    return StartShLaunchRequest(env=env).model_dump()


def _launch_row(env: dict) -> tuple:
    """The reader's row for a start.sh job: no name, its judge names' picks as text."""
    stored = _launch(env)["env"]
    picks = {name: stored[name] for name in jobs.JUDGE_ENV_NAMES if name in stored}
    return (JOB, None, json.dumps(picks))


def _session(*rows: tuple) -> MagicMock:
    """A session answering the judge read with *rows* of (job id, name, value)."""
    return MagicMock(execute=AsyncMock(return_value=list(rows)))


@pytest.mark.parametrize("submitter", ["alice", "bob"])
async def test_a_regrade_grades_with_the_start_sh_runs_judge(monkeypatch, submitter):
    """With no pick, its owner's regrade takes the run's judge and that judge's login;
    another person naming a judge never gets the owner's login."""
    source = MagicMock(
        job_id=JOB,
        submitted_by="alice",
        purged_at=None,
        source_agent_job_id=None,
        source_agent_provenance=None,
        env=[],
        gateway_route=None,
        environment="gcpbatch",
        sandbox_gpus=[],
        retained_output_ref=f"cas:sha256:abc:{JOB}",
        harbor_job_config={
            "start_sh": _launch(JUDGE | JUDGE_LOGIN),
            "agents": [{"name": "team-harness"}],
        },
    )
    source.credential_for.return_value = None
    trial = SimpleNamespace(
        trial_id=UUID(int=3),
        job_id=JOB,
        task_id=UUID(int=4),
        trial_name="task__1",
        submitted_by="alice",
        harbor_payload={},
    )
    task = SimpleNamespace(task_id=trial.task_id, archive_digest="digest")
    session = MagicMock()
    session.get = AsyncMock(side_effect=[trial, source, source])
    session.scalars = AsyncMock(return_value=[source])
    session.scalar = AsyncMock(side_effect=[trial, None])
    session.flush = AsyncMock()
    constructor = MagicMock(return_value=object())

    async def route(*_args, **_kwargs):
        """Replace the constructor after the regrade's SELECT statements."""
        monkeypatch.setattr(jobs, "JobSubmission", constructor)

    resolution = SimpleNamespace(
        cyclic=False, trial=trial, source_failure=None, trial_count=1
    )
    login = SimpleNamespace(
        credential_id=LOGIN,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
    )
    select = AsyncMock(return_value={CredentialRole.JUDGE: login})
    choice = SimpleNamespace(task=task, refusal=None)
    for name, value in {
        "may_grade": AsyncMock(return_value=True),
        "resolve_regrade_roots": AsyncMock(return_value={trial.trial_id: resolution}),
        "source_agent_failure_refusal": lambda *_: None,
        "run_scored": AsyncMock(return_value=True),
        "agent_outputs_recorded": lambda *_: True,
        "source_agent_refusal": lambda *_: None,
        "source_agent_requests": lambda *_: None,
        "campaign_regrade_refusal": AsyncMock(return_value=None),
        "regrade_task_choices": AsyncMock(return_value=[choice]),
        "latest_regrade_choice": AsyncMock(return_value=choice),
        "grading_evidence_refusal": lambda *_: None,
        "launch_lane_refusal": lambda *_: None,
        "regrade_lane_refusal": lambda *_: None,
        "task_reference": lambda *_: "cas:task",
        "replacement_images": AsyncMock(return_value=([], {})),
        "replacement_hold": lambda *_: {},
        "select_credentials_for_job": select,
        "raw_judge_credential_refusal": lambda *_, **__: None,
        "_subject_admits_raw_judge": lambda *_: True,
        "_lock_retry_scope_and_refuse_active": AsyncMock(),
        "grading_estimate_usd": lambda *_, **__: 1.0,
        "enforce_ceiling": AsyncMock(),
        "retry_organization": AsyncMock(return_value=None),
        "admit_launch": AsyncMock(return_value=None),
        "_regrade_judge_route": route,
        "_regrade_source_judge_route": route,
        "source_agent_provenance": AsyncMock(return_value=None),
    }.items():
        monkeypatch.setattr(jobs, name, value)
    own = submitter == "alice"

    async def regrade():
        """Press Retry grading as *submitter*; only another person must name a judge."""
        return await jobs.retry_grading_job(
            session,
            trial.trial_id,
            meter=MagicMock(),
            principal=MagicMock(user_id=submitter),
            storage=MagicMock(),
            env=None if own else {"REWARDKIT_JUDGE": "claude-code"},
            may_spend_owner_keys=False,
            purpose=jobs.REPLACE_GRADING if own else jobs.ADDITIONAL_GRADING,
        )

    if not own:
        with pytest.raises(jobs.JobSubmissionRefused, match="needs a judge credential"):
            await regrade()
        select.assert_not_awaited()
        return
    await regrade()

    queued = constructor.call_args.kwargs
    assert {row.name: row.value for row in queued["env"]} == {
        name: entry["value"] for name, entry in JUDGE.items()
    }
    assert [(c.role, c.credential_id) for c in queued["credentials"]] == [
        (CredentialRole.JUDGE, LOGIN)
    ]
    assert select.await_args_list[-1].kwargs["judge_credential_id"] == LOGIN


@pytest.mark.parametrize(
    "env, expected",
    [
        (JUDGE | JUDGE_LOGIN, ("claude-code", "claude-opus-5-5", "medium")),
        # Another harness's level beside the judge is its agents', not the judge's.
        (
            {
                "REWARDKIT_JUDGE": {"value": "codex"},
                "CLAUDE_CODE_MODEL_EFFORT": {"value": "high"},
            },
            ("codex", None, None),
        ),
        (JUDGE | {"REWARDKIT_MODEL": {"value": "sk-ant-" + "x" * 40}}, None),
        ({"REWARDKIT_JUDGE": {"credential": str(LOGIN)}}, None),
        ({}, None),
    ],
)
async def test_the_shared_reader_reads_a_start_sh_runs_judge(env, expected):
    """Only a reviewed selection of plain values is read, never a saved login."""
    session = _session(_launch_row(env))

    found = (await jobs.judge_selectors_for_jobs(session, [JOB])).get(JOB)

    assert (found and (found.backend, found.model, found.effort)) == expected


async def test_a_job_with_judge_rows_reads_as_before():
    """An ordinary run's rows are read as they are, a value no list admits included."""
    session = _session(
        (JOB, "REWARDKIT_JUDGE", "codex"), (JOB, "REWARDKIT_MODEL", "old/model")
    )

    found = await jobs.judge_selectors_for_jobs(session, [JOB])

    assert (found[JOB].backend, found[JOB].model) == ("codex", "old/model")
    assert session.execute.await_count == 1


async def test_the_judge_read_takes_the_judge_names_alone():
    """`args` and other values have no size limit, so the whole `start_sh` stays put."""
    session = _session()

    await jobs.judge_selectors_for_jobs(session, [JOB])

    statement = session.execute.await_args.args[0]
    sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    taken = re.findall(r"harbor_job_config *(\[[^]]*\]|(?:#>|->>?|\?) *'[^']*')", sql)
    assert sorted(taken) == sorted(
        ["? 'start_sh'"]
        + [f"#> '{{start_sh, env, {name}}}'" for name in jobs.JUDGE_ENV_NAMES]
    )


async def test_the_retry_grading_note_reads_the_shared_reader():
    """A start.sh run's page is told its judge, so it no longer says it had none."""
    source = JobSubmission(job_id=JOB, env=[JobEnv(name="IGNORED", value="x")])
    session = _session(_launch_row(JUDGE))

    assert await jobs.grading_source_judge(session, source) == "claude-code"
    assert await jobs.grading_source_judge(session, None) is None


@pytest.mark.parametrize(
    "extra, expected",
    [
        ({}, LOGIN),
        ({"JUDGE_ENV_ANTHROPIC_BASE_URL": {"credential": str(LOGIN)}}, LOGIN),
        ({"JUDGE_ENV_OPENAI_API_KEY": {"credential": str(UUID(int=8))}}, None),
        ({"ANTHROPIC_API_KEY": {"credential": str(UUID(int=8))}}, LOGIN),
    ],
)
def test_the_judges_login_is_the_one_its_names_pick(extra, expected):
    """One login across the judge's names is carried; two carry none."""
    assert jobs.start_sh_judge_login(_launch(JUDGE_LOGIN | extra)) == expected
