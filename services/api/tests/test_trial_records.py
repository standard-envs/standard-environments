"""A finished trial's files as rows: what is kept, what stays a file, who reads it."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_plugin_inputs import _batch_trial
from test_trial_artifacts_api import RUNNER

from ge_api.db.tables import (
    TrialRecord,
    TrialRecordFile,
)
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.trial_artifacts import (
    open_run_file_download,
    resolve_trial_artifacts,
)
from ge_api.services.trial_records import (
    record_kind,
    recorded,
    storable,
    walks,
)
from ge_core.native_projection_registry import HARNESS_LIVE_PROFILES
from ge_core.ports.identity import Principal, Role

#: Trajectories Harbor wrote for real runs: one Claude run and one Codex run.
CAPTURED = Path(__file__).resolve().parents[3] / "packages" / "ge-core" / "tests"
CLAUDE_CODE_TRACE = CAPTURED / "fixtures" / "claude-code-2.1.190-trajectory.json"
CODEX_TRACE = CAPTURED / "data" / "codex_live" / "trajectory.json"
#: The trial folder the shared test helpers write.
TRIAL = "widget__abc1234"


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
