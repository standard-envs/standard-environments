"""A finished trial's files as rows: what is kept, what stays a file, who reads it."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_plugin_inputs import _batch_trial
from test_trial_artifacts_api import AGENT, LEAKED, RUNNER, STRANGER, _run, _task

from ge_api.db.tables import (
    JobSubmission,
    Trial,
    TrialRecord,
    TrialRecordFile,
    TrialRecordText,
    TrialStep,
)
from ge_api.services import trial_records
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.task_qa_tools import QaTools
from ge_api.services.trace_metrics import outline_row, trajectory_harness
from ge_api.services.trial_artifacts import (
    open_run_file_download,
    resolve_trial_artifacts,
)
from ge_api.services.trial_records import (
    RECORD_VERSION,
    TEXT_CHUNK_CHARS,
    record_kind,
    recorded,
    recorded_file,
    recorded_paths,
    recorded_steps,
    recorded_window,
    save_trial_records,
    storable,
    trials_missing_records,
    walks,
)
from ge_core import file_scrub
from ge_core.models.task import TaskVisibility
from ge_core.native_projection_registry import HARNESS_LIVE_PROFILES
from ge_core.ports.identity import Principal, Role

#: Trajectories Harbor wrote for real runs: one Claude run and one Codex run.
CAPTURED = Path(__file__).resolve().parents[3] / "packages" / "ge-core" / "tests"
CLAUDE_CODE_TRACE = CAPTURED / "fixtures" / "claude-code-2.1.190-trajectory.json"
CODEX_TRACE = CAPTURED / "data" / "codex_live" / "trajectory.json"
#: The trial folder the shared test helpers write.
TRIAL = "widget__abc1234"


async def _local_trial(session, tmp_path, *, steps: dict[str, Path] | None = None):
    """A finished trial on this host, with real trajectories in a V9-shaped folder."""
    task = await _task(session, name="records", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task, submitted_by=RUNNER)
    trial.finished_at = datetime(2026, 11, 1, tzinfo=UTC)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    root = Path(job.output_dir) / TRIAL
    (root / "trial.log").write_text("trial started\ntrial finished\n")
    (root / "result.json").write_text(json.dumps({"verifier_result": {"reward": 0.5}}))
    (root / "exception.txt").write_text(f"token {LEAKED} leaked\n")
    (root / "config.json").write_text("{}")
    for name, trace in (steps or {}).items():
        agent = root / "steps" / name / "agent"
        verifier = root / "steps" / name / "verifier"
        agent.mkdir(parents=True)
        verifier.mkdir(parents=True)
        (agent / "trajectory.json").write_bytes(trace.read_bytes())
        (agent / f"{AGENT}.txt").write_text("raw agent output\n")
        (verifier / "reward.json").write_text('{"reward": 0.5}')
        (verifier / "reward-details.json").write_text('{"criteria": []}')
        (verifier / "test-stdout.txt").write_text("1 passed\n")
    await session.commit()
    return trial, job


async def _stored_trial(session, tmp_path):
    """A finished trial whose only copy is the phase tree a lane shipped."""
    trial, job, lane_outputs = await _batch_trial(
        session, tmp_path, submitted_by=RUNNER
    )
    trial.finished_at = datetime(2026, 11, 1, tzinfo=UTC)
    await session.commit()
    return trial, job, lane_outputs


async def _served(
    session, trial, storage, lane_outputs: LaneOutputStorage | None, path
) -> bytes:
    """The exact bytes a reader of the file is served."""
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    resolved = await resolve_trial_artifacts(
        session,
        principal,
        trial.trial_id,
        storage=storage,
        original_storage=storage,
        lane_output_storage=lane_outputs,
        secrets=None,
    )
    assert resolved is not None
    download = open_run_file_download(resolved, path)
    assert download is not None
    return "".join(download.chunks).encode()


async def _current(session, trial_id: UUID) -> TrialRecord:
    """The one complete record of a trial."""
    record = await session.scalar(
        sa.select(TrialRecord).where(
            TrialRecord.trial_id == trial_id, TrialRecord.complete
        )
    )
    assert record is not None
    return record


async def _files(session, record: TrialRecord) -> dict[str, TrialRecordFile]:
    """A record's files by the path after the trial folder."""
    rows = await session.scalars(
        sa.select(TrialRecordFile).where(TrialRecordFile.record_id == record.record_id)
    )
    return {row.path.removeprefix(f"{TRIAL}/"): row for row in rows}


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (f"{TRIAL}/steps/security/agent/trajectory.json", "trajectory"),
        (f"{TRIAL}/agent/trajectory.json", "trajectory"),
        ("harbor.log", "log"),
        ("job.log", "log"),
        (f"{TRIAL}/trial.log", "log"),
        (f"{TRIAL}/exception.txt", "log"),
        (f"{TRIAL}/image-build-environment.jsonl", "log"),
        ("result.json", "grading"),
        (f"{TRIAL}/result.json", "grading"),
        (f"{TRIAL}/verifier/ctrf.json", "grading"),
        (f"{TRIAL}/verifier/artifacts/report.txt", "grading"),
        (f"{TRIAL}/steps/validator/verifier/reward-details.json", "grading"),
        (f"{TRIAL}/steps/tests/verifier/test-stdout.txt", "grading"),
        # Raw agent output, retained outputs and run settings stay files.
        (f"{TRIAL}/steps/security/agent/codex.txt", None),
        (f"{TRIAL}/agent/claude-code.txt", None),
        (f"{TRIAL}/agent/grok-build-cli.log", None),
        (f"{TRIAL}/agent/mini-swe-agent.trajectory.json", None),
        (f"{TRIAL}/steps/x/agent/sessions/2026/10/22/rollout-1.jsonl", None),
        (f"{TRIAL}/steps/x/state/files/workspace/review/findings.json", None),
        (f"{TRIAL}/steps/x/artifacts/manifest.json", None),
        (f"{TRIAL}/artifacts/output.tar.gz", None),
        (f"{TRIAL}/config.json", None),
        (f"{TRIAL}/lock.json", None),
        (f"{TRIAL}/result.json.pre-regrade", None),
    ],
)
def test_a_path_says_what_it_records(path, kind):
    """The shapes come from 800 sampled production trials on Nov 1."""
    assert record_kind(path, TRIAL) == kind


@pytest.mark.parametrize("agent", [*sorted(HARNESS_LIVE_PROFILES), "new-cli"])
def test_a_failed_runs_cli_log_records_under_its_registered_name(agent):
    """An agent folder with no ATIF failed; its CLI's own log records, by the name the
    harness registry gives it, while a file outside `FAILED_RUN_LOGS` there does not."""
    row = HARNESS_LIVE_PROFILES.get(agent)
    log = row.agent_log_name if row else f"{agent}.txt"
    failed = [f"{TRIAL}/agent/{log}", f"{TRIAL}/agent/state.db", f"{TRIAL}/trial.log"]
    paired = [f"{TRIAL}/steps/a/agent/{log}", f"{TRIAL}/steps/a/agent/trajectory.json"]

    kinds = recorded([*failed, *paired], TRIAL, agent)

    assert kinds == {
        f"{TRIAL}/agent/{log}": "log",
        f"{TRIAL}/trial.log": "log",
        f"{TRIAL}/steps/a/agent/trajectory.json": "trajectory",
    }


def test_listing_walks_only_where_records_live():
    """A run with thousands of retained outputs cannot push a log out of the listing."""
    for directory in (
        "",
        TRIAL,
        f"{TRIAL}/agent",
        f"{TRIAL}/steps",
        f"{TRIAL}/steps/security",
        f"{TRIAL}/steps/security/agent",
        f"{TRIAL}/steps/security/verifier/artifacts",
    ):
        assert walks(directory, TRIAL), directory
    for directory in (
        f"{TRIAL}/artifacts",
        f"{TRIAL}/agent/sessions",
        f"{TRIAL}/steps/security/state",
        f"{TRIAL}/steps/security/agent/sessions",
    ):
        assert not walks(directory, TRIAL), directory


def test_a_value_postgres_refuses_keeps_its_place():
    """No NUL, unpaired surrogate or NaN reaches a text or JSONB column."""
    value = {
        "a\x00": ["x\x00y", {"b": "\ud83d"}],
        "n": 1,
        "cost": 0.5,
        "lost": float("nan"),
        "over": float("inf"),
        "pair": "\U0001f600",
    }
    assert storable(value) == {
        "a�": ["x�y", {"b": "?"}],
        "n": 1,
        "cost": 0.5,
        "lost": None,
        "over": None,
        "pair": "\U0001f600",
    }


























async def _recorded_log(session, tmp_path, api_app, log: str) -> TrialRecordFile:
    """The file row of a finished trial whose `trial.log` is *log*."""
    trial, job = await _local_trial(session, tmp_path)
    (Path(job.output_dir) / TRIAL / "trial.log").write_text(log)
    await session.commit()
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    record = await _current(session, trial.trial_id)
    return (await _files(session, record))["trial.log"]














async def _revoked_capture_trial(session, tmp_path, secrets, storage):
    """A copied trial whose launch capture was then revoked, as its purge marks it."""
    from ge_api.db.tables import JobLogRedactionContext
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    trial, _job = await _local_trial(session, tmp_path)
    context = await record_job_log_redaction_context(
        session, secrets, trial.job_id, ["Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"]
    )
    context_id = context.context_id
    await session.commit()
    saved = await save_trial_records(
        session, trial.trial_id, secrets=secrets, storage=storage
    )
    assert saved is not None and saved["state"] == "available"
    first_id = (await _current(session, trial.trial_id)).record_id
    revoked = await session.get(JobLogRedactionContext, context_id)
    assert revoked is not None
    revoked.invalidated_at = datetime.now(UTC)
    await session.commit()
    return trial, first_id














async def _copies(session, trial_id: UUID) -> int:
    """How many records a trial holds, finished or not."""
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialRecord)
        .where(TrialRecord.trial_id == trial_id)
    )
    assert count is not None
    return count












