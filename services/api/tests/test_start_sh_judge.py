"""The judge of a run of a package's own `start.sh`, kept in the run's `.env` picks."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobEnv, JobSandboxImage, JobSubmission
from ge_api.schemas import SandboxSelection, StartShLaunchRequest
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
BASE, PINNED = "python:3.13-slim", "registry.example/python@sha256:" + "a" * 64
KEPT = "registry.example/kept@sha256:" + "b" * 64
#: What `resolve_sandbox` returns for the task on the machine its launcher ran on.
ADMITTED = {
    "project_id": "estate",
    "region": "us-central1",
    "machine_type": "e2-custom-8-16384",
    "provisioning_model": "STANDARD",
    "disk_gb": 100,
    "images": {BASE: PINNED},
}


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


def _job(job_id: UUID, config: dict, **changes: object) -> MagicMock:
    """alice's finished job on *config*, on the machine a launcher gets."""
    job = MagicMock(
        job_id=job_id,
        submitted_by="alice",
        purged_at=None,
        source_agent_job_id=None,
        source_agent_provenance=None,
        env=[],
        gateway_route=None,
        environment="gcpbatch",
        sandbox_project_id=ADMITTED["project_id"],
        sandbox_region=ADMITTED["region"],
        sandbox_machine_type=ADMITTED["machine_type"],
        sandbox_provisioning_model=ADMITTED["provisioning_model"],
        sandbox_disk_gib=ADMITTED["disk_gb"],
        sandbox_gpus=[],
        sandbox_graded_in_place="start_sh" in config,
        retained_output_ref=f"cas:sha256:abc:{JOB}",
        harbor_job_config=config,
    )
    job.credential_for.return_value = None
    job.configure_mock(**changes)
    return job


def _trial(number: int, job_id: UUID) -> SimpleNamespace:
    """alice's trial of the one task, recorded by *job_id*."""
    return SimpleNamespace(
        trial_id=UUID(int=number),
        job_id=job_id,
        task_id=UUID(int=4),
        trial_name="task__1",
        submitted_by="alice",
        harbor_payload={},
    )


def _regrade(
    monkeypatch, source: MagicMock, regraded: MagicMock | None = None
) -> SimpleNamespace:
    """The press of Retry grading on *source*'s trial, or on that of its earlier
    regrade *regraded*, with what it queues, admits and selects."""
    root = _trial(3, source.job_id)
    trial = root if regraded is None else _trial(5, regraded.job_id)
    task = SimpleNamespace(task_id=root.task_id, archive_digest="digest")
    session = MagicMock()
    session.get = AsyncMock(side_effect=[trial, regraded or source, source])
    session.scalars = AsyncMock(return_value=[job for job in (source, regraded) if job])
    walked = [] if trial is root else [root]
    session.scalar = AsyncMock(side_effect=[trial, *walked, None])
    session.flush = AsyncMock()
    constructor = MagicMock(return_value=object())

    async def route(*_args, **_kwargs):
        """Replace the constructor after the regrade's SELECT statements."""
        monkeypatch.setattr(jobs, "JobSubmission", constructor)

    resolution = SimpleNamespace(
        cyclic=False, trial=root, source_failure=None, trial_count=1
    )
    login = SimpleNamespace(
        credential_id=LOGIN,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
    )
    select = AsyncMock(return_value={CredentialRole.JUDGE: login})
    choice = SimpleNamespace(task=task, refusal=None)
    kept = [JobSandboxImage(reference=BASE, registry_reference=KEPT)]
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
        "read_task_requires_judge": AsyncMock(return_value=False),
        "grading_evidence_refusal": lambda *_: None,
        "launch_lane_refusal": lambda *_: None,
        "regrade_lane_refusal": lambda *_: None,
        "task_reference": lambda *_: "cas:task",
        "replacement_images": AsyncMock(return_value=(kept, {})),
        "replacement_hold": lambda *_: {},
        "select_credentials_for_job": select,
        "raw_judge_credential_refusal": lambda *_, **__: None,
        "_subject_admits_raw_judge": AsyncMock(return_value=True),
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
    admit = AsyncMock(return_value=(ADMITTED, {"wait_reason": "image_publish"}))

    async def press(submitter: str = "alice", env: dict | None = None) -> None:
        """Press it as *submitter*; only another person must name a judge."""
        own = submitter == "alice"
        await jobs.retry_grading_job(
            session,
            trial.trial_id,
            meter=MagicMock(),
            principal=MagicMock(user_id=submitter),
            storage=MagicMock(),
            env=env if own else {"REWARDKIT_JUDGE": "claude-code"},
            admit_version=admit,
            may_spend_owner_keys=False,
            purpose=jobs.REPLACE_GRADING if own else jobs.ADDITIONAL_GRADING,
        )

    return SimpleNamespace(
        press=press,
        queued=constructor,
        admit=admit,
        select=select,
        task=task,
        session=session,
        trial=trial,
    )


def _start_sh_job() -> MagicMock:
    """A finished start.sh run that picked a judge and its login."""
    return _job(
        JOB,
        {
            "start_sh": _launch(JUDGE | JUDGE_LOGIN),
            "agents": [{"name": "team-harness"}],
        },
    )


@pytest.mark.parametrize("submitter", ["alice", "bob"])
async def test_a_regrade_grades_with_the_start_sh_runs_judge(monkeypatch, submitter):
    """With no pick, its owner's regrade takes the run's judge and that judge's login;
    another person naming a judge never gets the owner's login."""
    regrade = _regrade(monkeypatch, _start_sh_job())

    if submitter != "alice":
        with pytest.raises(jobs.JobSubmissionRefused, match="needs a judge credential"):
            await regrade.press(submitter)
        regrade.select.assert_not_awaited()
        return
    await regrade.press()

    queued = regrade.queued.call_args.kwargs
    assert {row.name: row.value for row in queued["env"]} == {
        name: entry["value"] for name, entry in JUDGE.items()
    }
    assert [(c.role, c.credential_id) for c in queued["credentials"]] == [
        (CredentialRole.JUDGE, LOGIN)
    ]
    selected = regrade.select.await_args_list[-1].kwargs
    assert selected["judge_credential_id"] == LOGIN


async def test_a_regrade_keeps_the_model_only_the_script_was_given(monkeypatch):
    """A judge named in the request, with its model and effort in `start_sh.env`,
    grades again with all three and its login."""
    source = _start_sh_job()
    source.env = [JobEnv(name="REWARDKIT_JUDGE", value="claude-code")]
    regrade = _regrade(monkeypatch, source)

    await regrade.press()

    queued = regrade.queued.call_args.kwargs
    assert {row.name: row.value for row in queued["env"]} == {
        name: entry["value"] for name, entry in JUDGE.items()
    }
    assert [c.credential_id for c in queued["credentials"]] == [LOGIN]


async def test_a_picked_judge_replaces_a_row_no_list_admits(monkeypatch):
    """An ordinary run's judge may be off today's lists; naming another still grades."""
    source = _job(JOB, {"tasks": []}, sandbox_images=[])
    source.env = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="old/model"),
    ]
    source.credential_for.return_value = LOGIN
    regrade = _regrade(monkeypatch, source)

    await regrade.press(env={"REWARDKIT_JUDGE": "claude-code"})

    queued = regrade.queued.call_args.kwargs
    assert {row.name: row.value for row in queued["env"]} == {
        "REWARDKIT_JUDGE": "claude-code"
    }


@pytest.mark.parametrize("again", [False, True])
async def test_a_regrade_of_a_start_sh_run_gets_the_graders_images(monkeypatch, again):
    """The launch froze no image, so its task is admitted, on a second press too, whose
    last grading no longer says start.sh; no agent is queued."""
    earlier = {"tasks": [], "source_jobs": [{"action": "regrade"}]}
    regraded = _job(UUID(int=6), earlier, source_agent_job_id=JOB) if again else None
    regrade = _regrade(monkeypatch, _start_sh_job(), regraded)

    await regrade.press()

    [(task, selection)] = [call.args for call in regrade.admit.await_args_list]
    assert task is regrade.task
    # The route validates the selection before it admits the task.
    assert SandboxSelection.model_validate(selection).kwargs() == {
        name: value for name, value in ADMITTED.items() if name != "images"
    }
    queued = regrade.queued.call_args.kwargs
    assert [
        (image.reference, image.registry_reference)
        for image in queued["sandbox_images"]
    ] == [(BASE, PINNED)]
    assert not queued["harbor_job_config"].keys() & {"start_sh", "agents"}
    # The wait its admission asked for stays.
    assert queued["wait_reason"] == "image_publish"


@pytest.mark.parametrize("launcher", [False, True])
async def test_a_regrade_of_a_run_we_graded_keeps_the_images_it_ran_on(
    monkeypatch, launcher
):
    """On its own version and lane no such run is admitted again, a start.sh one whose
    grader was ours included."""
    config: dict = {"agents": [{"name": "codex"}]} | (
        {"start_sh": {}} if launcher else {}
    )
    regrade = _regrade(monkeypatch, _job(JOB, config, sandbox_graded_in_place=False))

    await regrade.press()

    regrade.admit.assert_not_awaited()
    [image] = regrade.queued.call_args.kwargs["sandbox_images"]
    assert image.registry_reference == KEPT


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


@pytest.mark.parametrize("rows_first", [True, False])
async def test_a_start_sh_job_with_judge_rows_shows_the_rows(rows_first):
    """Its launcher is told the name as picked, and our grader ran the row's; the
    database may send either first."""
    rows = [(JOB, "REWARDKIT_JUDGE", "codex"), (JOB, "REWARDKIT_MODEL", "gpt-6-luna")]
    launch = _launch_row(JUDGE)
    session = _session(*([*rows, launch] if rows_first else [launch, *rows]))

    found = await jobs.judge_selectors_for_jobs(session, [JOB])

    judge = found[JOB]
    assert (judge.backend, judge.model, judge.effort) == ("codex", "gpt-6-luna", None)


@pytest.mark.parametrize(
    "launch, row, expected",
    [
        (JUDGE, "claude-code", ("claude-code", "claude-opus-5-5", "medium")),
        # A saved key's gateway route is what graded, not the name the script got.
        (
            {"REWARDKIT_JUDGE": {"value": "openrouter/openai/gpt-6-luna"}},
            "openai/byok/openrouter/openai/gpt-6-luna",
            ("openai/byok/openrouter/openai/gpt-6-luna", None, None),
        ),
    ],
)
async def test_a_judge_row_is_read_with_what_only_the_script_was_given(
    launch, row, expected
):
    """The row names the judge; its model and effort may be in `start_sh.env` alone."""
    session = _session((JOB, "REWARDKIT_JUDGE", row), _launch_row(launch))

    judge = (await jobs.judge_selectors_for_jobs(session, [JOB]))[JOB]

    assert (judge.backend, judge.model, judge.effort) == expected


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
