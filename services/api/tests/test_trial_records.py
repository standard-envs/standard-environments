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


async def test_a_finished_trial_keeps_its_trajectories_logs_and_grading(
    session, users, tmp_path, api_app
):
    """Each recorded file carries the digest and size of what its readers are served."""
    trial, _job = await _local_trial(
        session, tmp_path, steps={"security": CODEX_TRACE, "tests": CLAUDE_CODE_TRACE}
    )
    storage = api_app.state.services.storage

    result = await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )

    record = await _current(session, trial.trial_id)
    assert record.extractor_version == RECORD_VERSION
    files = await _files(session, record)
    assert result == {"state": "available", "files": len(files)}
    assert {
        "exception.txt",
        "harbor.log",
        "result.json",
        "steps/security/agent/trajectory.json",
        "steps/security/verifier/reward-details.json",
        "steps/security/verifier/reward.json",
        "steps/security/verifier/test-stdout.txt",
        "steps/tests/agent/trajectory.json",
        "steps/tests/verifier/test-stdout.txt",
        "trial.log",
    } <= set(files)
    security = files["steps/security/agent/trajectory.json"]
    assert (security.kind, security.phase) == ("trajectory", "security")
    raw = await _served(session, trial, storage, None, security.path)
    assert security.digest == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert security.size_bytes == len(raw)
    assert (files["trial.log"].kind, files["trial.log"].phase) == ("log", None)
    assert files["steps/tests/verifier/reward.json"].kind == "grading"
    assert files["steps/tests/verifier/reward.json"].phase == "tests"


@pytest.mark.parametrize("trace", [CODEX_TRACE, CLAUDE_CODE_TRACE])
async def test_rows_read_as_the_file_does(session, users, tmp_path, api_app, trace):
    """Real ATIF comes back step for step, with the outline Task QA builds."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": trace})
    storage = api_app.state.services.storage
    await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )
    record = await _current(session, trial.trial_id)
    file = (await _files(session, record))["steps/review/agent/trajectory.json"]
    document = json.loads(await _served(session, trial, storage, None, file.path))

    steps = await recorded_steps(session, file, 0, len(document["steps"]) + 1)

    assert file.step_count == len(document["steps"]) == len(steps)
    assert file.details == {
        key: document[key] for key in ("agent", "session_id", "final_metrics")
    }
    harness = trajectory_harness(document)
    for index, (row, step) in enumerate(zip(steps, document["steps"], strict=True)):
        assert row.body == step
        expected = outline_row(index, step, harness)
        expected.pop("index")
        assert {key: getattr(row, key) for key in expected} == expected


async def test_a_single_step_trajectory_is_a_row_too(session, users, tmp_path, api_app):
    """A one-step trial and an empty one record as they read."""
    one = tmp_path / "one.json"
    one.write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.6",
                "session_id": "s",
                "agent": {"name": "codex", "version": "1"},
                "steps": [{"step_id": 1, "source": "agent", "message": "done"}],
                "final_metrics": {"total_steps": 1},
            }
        )
    )
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"session_id": "s", "steps": []}))
    trial, _job = await _local_trial(
        session, tmp_path, steps={"one": one, "none": empty}
    )
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    files = await _files(session, await _current(session, trial.trial_id))
    assert files["steps/one/agent/trajectory.json"].step_count == 1
    assert files["steps/none/agent/trajectory.json"].step_count == 0


async def test_raw_agent_output_and_binary_files_stay_files(
    session, users, tmp_path, api_app
):
    """Nothing the plan leaves in storage is copied, even when it reads as text."""
    trial, job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    root = Path(job.output_dir) / TRIAL
    (root / "steps" / "review" / "verifier" / "world.db").write_bytes(
        b"SQLite format 3\x00" + bytes(64)
    )
    await session.commit()
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    files = await _files(session, await _current(session, trial.trial_id))
    assert f"steps/review/agent/{AGENT}.txt" not in files
    assert f"agent/{AGENT}.txt" not in files
    assert "steps/review/verifier/world.db" not in files
    assert "config.json" not in files


async def test_a_step_with_no_trajectory_records_its_cli_log(
    session, users, tmp_path, api_app
):
    """A step whose agent wrote no ATIF keeps its CLI log as rows, in that step; its
    neighbour's log beside an ATIF and the failed step's databases stay files."""
    trial, job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    failed = Path(job.output_dir) / TRIAL / "steps" / "tests" / "agent"
    failed.mkdir(parents=True)
    (failed / f"{AGENT}.txt").write_text("error: the model refused the request\n")
    (failed / "antigravity-conversation.db").write_bytes(
        b"SQLite format 3\x00" + bytes(64)
    )
    await session.commit()

    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )

    files = await _files(session, await _current(session, trial.trial_id))
    log = files[f"steps/tests/agent/{AGENT}.txt"]
    assert (log.kind, log.phase) == ("log", "tests")
    assert f"steps/review/agent/{AGENT}.txt" not in files
    assert "steps/tests/agent/antigravity-conversation.db" not in files


async def test_a_failed_runs_logs_record_at_any_depth(
    session, users, tmp_path, api_app
):
    """A failed step keeps the logs, streams and stderr its CLI left, nested ones too
    (pi's sessions, opencode's log folder); databases, data and a paired stream stay."""
    trial, job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    root = Path(job.output_dir) / TRIAL / "steps"
    (root / "review" / "agent" / "antigravity-stream.jsonl").write_text('{"e":1}\n')
    failed = root / "tests" / "agent"
    data = failed / "opencode" / "xdg-data" / "opencode"
    (failed / "pi" / "sessions").mkdir(parents=True)
    (data / "log").mkdir(parents=True)
    (data / "storage").mkdir()
    session_log = "pi/sessions/2026-09-16T16-45-35-259Z_01a0ab1c.jsonl"
    (failed / session_log).write_text('{"type":"session"}\n')
    (data / "log" / "opencode.log").write_text("INFO service=server started\n")
    (failed / "antigravity-cli.err").write_text("error: quota exhausted\n")
    (data / "opencode.db").write_bytes(b"SQLite format 3\x00" + bytes(64))
    (data / "storage" / "session-1").write_text("{}")
    await session.commit()

    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )

    files = await _files(session, await _current(session, trial.trial_id))
    agent = "steps/tests/agent"
    for path in (session_log, "opencode/xdg-data/opencode/log/opencode.log"):
        assert files[f"{agent}/{path}"].kind == "log", path
    assert files[f"{agent}/antigravity-cli.err"].kind == "log"
    assert f"{agent}/opencode/xdg-data/opencode/opencode.db" not in files
    assert f"{agent}/opencode/xdg-data/opencode/storage/session-1" not in files
    assert "steps/review/agent/antigravity-stream.jsonl" not in files


async def test_a_stored_trees_walk_reads_its_manifest_once(
    session, users, tmp_path, api_app, monkeypatch
):
    """Review (pre-push, 2026-11-03): a failed agent folder is walked whole, so the
    walk must not re-read and re-scrub a stored tree's manifest for each directory."""
    from ge_api.services import trial_artifacts

    trial, _job, lane_outputs = await _stored_trial(session, tmp_path)
    storage = api_app.state.services.storage
    resolved = await resolve_trial_artifacts(
        session,
        Principal(user_id=RUNNER, role=Role.CONTRIBUTOR),
        trial.trial_id,
        storage=storage,
        original_storage=storage,
        lane_output_storage=lane_outputs,
        secrets=None,
    )
    assert resolved is not None and resolved.tree is not None
    reads: list[bool] = []
    manifest_rows = trial_artifacts._manifest_run_rows

    def counted(stored):  # noqa: ANN001, ANN202
        """Read the manifest, noting each read."""
        reads.append(True)
        return manifest_rows(stored)

    monkeypatch.setattr(trial_artifacts, "_manifest_run_rows", counted)
    try:
        paths = recorded_paths(resolved)
    finally:
        await resolved.aclose()

    assert paths and len(reads) == 1


async def test_a_shipped_tree_records_like_a_local_one(
    session, users, tmp_path, api_app
):
    """Every lane reads through one listing, so a bucket's trial is no special case."""
    trial, _job, lane_outputs = await _stored_trial(session, tmp_path)
    storage = api_app.state.services.storage

    result = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=storage,
        lane_output_storage=lane_outputs,
    )

    assert result is not None and result["state"] == "available"
    files = await _files(session, await _current(session, trial.trial_id))
    assert "harbor.log" in files
    assert files["agent/trajectory.json"].step_count is not None
    assert files["agent/trajectory.json"].size_bytes > 0


async def test_a_secret_in_a_recorded_file_is_scrubbed(
    session, users, tmp_path, api_app
):
    """Rows hold what a reader is served, never the file's raw bytes."""
    trial, _job = await _local_trial(session, tmp_path)
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    record = await _current(session, trial.trial_id)
    text = await session.scalar(
        sa.select(TrialRecordText.text).where(
            TrialRecordText.record_id == record.record_id,
            TrialRecordText.path == f"{TRIAL}/exception.txt",
        )
    )
    assert text is not None and "leaked" in text
    assert LEAKED not in text


async def test_a_saved_key_with_no_known_shape_is_masked_in_the_copy(
    session, users, tmp_path, api_app
):
    """TM-03: the copy is masked by the run's exact credentials, as the file is served,
    so a key with no vendor prefix never reaches Task QA's rows."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    trial, _job = await _local_trial(session, tmp_path)
    log = Path(str(trial.trial_uri).removeprefix("file://")) / "exception.txt"
    log.write_text(f"calling the endpoint with {opaque}\n")
    secrets = api_app.state.services.secrets
    await record_job_log_redaction_context(session, secrets, trial.job_id, [opaque])
    await session.commit()
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=secrets,
        storage=api_app.state.services.storage,
    )
    record = await _current(session, trial.trial_id)
    text = await session.scalar(
        sa.select(TrialRecordText.text).where(
            TrialRecordText.record_id == record.record_id,
            TrialRecordText.path == f"{TRIAL}/exception.txt",
        )
    )
    assert text is not None and "calling the endpoint" in text
    assert opaque not in text


async def test_a_nul_in_a_real_run_cannot_lose_the_record(
    session, users, tmp_path, api_app
):
    """Tool output can hold bytes Postgres refuses; the rest of the step survives."""
    trace = tmp_path / "nul.json"
    trace.write_text(
        json.dumps(
            {
                "session_id": "s",
                "steps": [
                    {"step_id": 1, "source": "agent", "message": "a\x00b \ud83d end"}
                ],
            }
        )
    )
    trial, job = await _local_trial(session, tmp_path, steps={"review": trace})
    (Path(job.output_dir) / TRIAL / "trial.log").write_bytes(b"before\x00after\n")
    await session.commit()
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    record = await _current(session, trial.trial_id)
    body = await session.scalar(
        sa.select(TrialStep.body).where(TrialStep.record_id == record.record_id)
    )
    assert body["message"] == "a�b ? end"


async def test_a_long_file_spans_chunks_and_reads_back_whole(
    session, users, tmp_path, api_app
):
    """A window and a search cross chunk boundaries with no file held in the app."""
    trial, job = await _local_trial(session, tmp_path)
    log = "".join(f"line {number}\n" for number in range(40_000))
    assert len(log) > TEXT_CHUNK_CHARS * 2
    (Path(job.output_dir) / TRIAL / "trial.log").write_text(log)
    await session.commit()
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    record = await _current(session, trial.trial_id)
    chunks = list(
        await session.scalars(
            sa.select(TrialRecordText.text)
            .where(
                TrialRecordText.record_id == record.record_id,
                TrialRecordText.path == f"{TRIAL}/trial.log",
            )
            .order_by(TrialRecordText.position)
        )
    )
    assert len(chunks) > 2
    assert "".join(chunks) == log
    file = (await _files(session, record))["trial.log"]

    first = await recorded_window(session, file, {"offset": 10})
    assert first["content"] == log[10:24010]
    assert first["offset"] == 10
    assert first["next_offset"] == 24010

    needle = "line 39000\n"
    found = await recorded_window(session, file, {"search": "LINE 39000\n"})
    start = log.index(needle) - 1000
    assert found["offset"] == start
    assert found["content"] == log[start : start + 24000]

    assert await recorded_window(session, file, {"search": "never there"}) == {
        "matches": [],
        "content": "",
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


async def test_a_window_from_rows_reads_as_the_file_reader_does(
    session, users, tmp_path, api_app
):
    """Offsets, the file's end and a match across chunks agree with `text_window`."""
    chunk = TEXT_CHUNK_CHARS

    def lines(size: int) -> str:
        """*size* characters of an ordinary log, so a window sits at an exact offset."""
        return ("." * 79 + "\n") * (size // 80) + "." * (size % 80)

    log = lines(chunk - 3) + "Needle" + lines(chunk - 20) + "Straße" + lines(20)
    file = await _recorded_log(session, tmp_path, api_app, log)

    for args in (
        {},
        {"offset": 7},
        {"offset": chunk - 10},
        {"offset": chunk},
        {"offset": len(log) - 24_000},
        {"offset": len(log) - 24_001},
        {"offset": len(log)},
        {"offset": chunk * 3},
        {"search": "NEEDLE"},
        {"search": "needle", "offset": chunk - 2},
        {"search": "STRASSE"},
        {"search": "STRASSE", "offset": len(log) - 5},
        {"search": "."},
        {"search": ".", "offset": chunk + 5},
        {"search": "absent"},
    ):
        served = QaTools.text_window(log, args, {})
        served.pop("source")
        same = await recorded_window(session, file, args) == served
        assert same, args


async def test_a_page_of_a_log_touches_no_chunk_before_it(
    session, users, tmp_path, api_app
):
    """A read costs what it returns: joining the file from its start would shift it."""
    log = "".join(f"line {number}\n" for number in range(40_000))
    file = await _recorded_log(session, tmp_path, api_app, log)
    await session.execute(
        sa.delete(TrialRecordText).where(
            TrialRecordText.record_id == file.record_id,
            TrialRecordText.path == file.path,
            TrialRecordText.position == 0,
        )
    )

    offset = TEXT_CHUNK_CHARS * 2 + 5
    window = await recorded_window(session, file, {"offset": offset})
    same = window["content"] == log[offset : offset + 24_000]
    assert same
    found = await recorded_window(
        session, file, {"search": "line 39000\n", "offset": offset}
    )
    assert found["offset"] == log.index("line 39000\n") - 1000


async def test_a_retry_changes_nothing_and_a_regrade_replaces_the_rows(
    session, users, tmp_path, api_app
):
    """The record follows the same revision key as the metrics saved beside it."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    storage = api_app.state.services.storage
    await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )
    first_id = (await _current(session, trial.trial_id)).record_id

    assert await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    ) == {"state": "current"}
    assert (await _current(session, trial.trial_id)).record_id == first_id

    current = await session.get(Trial, trial.trial_id, populate_existing=True)
    assert current is not None
    current.harbor_payload = {"verifier_result": {"reward": 1.0}}
    await session.commit()
    assert await trials_missing_records(session, stored_only=True) == [trial.trial_id]

    await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )

    assert (await _current(session, trial.trial_id)).record_id != first_id
    assert await session.get(TrialRecord, first_id) is None
    left = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialStep)
        .where(TrialStep.record_id == first_id)
    )
    assert left == 0
    assert await trials_missing_records(session, stored_only=True) == []


async def test_rows_from_an_older_revision_are_not_read(
    session, users, tmp_path, api_app
):
    """A regrade waits for the reconcile with the reader on the file, never old rows."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    path = f"{TRIAL}/steps/review/agent/trajectory.json"
    reader = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    assert await recorded_file(session, reader, trial.trial_id, path) is not None

    current = await session.get(Trial, trial.trial_id, populate_existing=True)
    assert current is not None
    current.harbor_payload = {"regraded": True}
    await session.commit()

    assert await recorded_file(session, reader, trial.trial_id, path) is None


async def test_a_copy_that_stopped_part_way_is_never_read_and_is_retried(
    session, users, tmp_path, api_app, monkeypatch
):
    """A failure leaves no readable rows and a mark the reconcile picks up."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    storage = api_app.state.services.storage
    real = trial_records.open_run_file_download
    opened: list[str] = []

    def fails_on_the_second_file(resolved, path):
        """Serve one file, then fail as a storage outage would."""
        opened.append(path)
        if len(opened) > 1:
            raise OSError("bucket unavailable")
        return real(resolved, path)

    monkeypatch.setattr(
        trial_records, "open_run_file_download", fails_on_the_second_file
    )
    with pytest.raises(OSError, match="bucket unavailable"):
        await save_trial_records(
            session,
            trial.trial_id,
            secrets=api_app.state.services.secrets,
            storage=storage,
        )

    await session.rollback()
    reader = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    path = f"{TRIAL}/steps/review/agent/trajectory.json"
    assert await recorded_file(session, reader, trial.trial_id, path) is None
    assert await trials_missing_records(session, stored_only=True) == [trial.trial_id]

    monkeypatch.setattr(trial_records, "open_run_file_download", real)
    saved = await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )
    assert saved is not None and saved["state"] == "available"
    assert await recorded_file(session, reader, trial.trial_id, path) is not None
    rows = list(
        await session.scalars(
            sa.select(TrialRecord).where(TrialRecord.trial_id == trial.trial_id)
        )
    )
    assert [row.complete for row in rows] == [True]


# Review (PR 1899), shown invalid: the exact-scrubber cases stay beside the record
# tests whose `_local_trial` and storage setup they share; CLAUDE.md sets no file
# length, and each save names its secret store as the service's callers do.
async def test_a_copy_with_no_exact_scrubber_keeps_its_mark_and_is_retried(
    session, users, tmp_path, api_app, monkeypatch
):
    """A vault outage leaves an unread mark and no rows; the retry masks and seals."""
    from ge_api.services.job_log_redaction import record_job_log_redaction_context

    opaque = "Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    trial, _job = await _local_trial(session, tmp_path)
    log = Path(str(trial.trial_uri).removeprefix("file://")) / "exception.txt"
    log.write_text(f"calling the endpoint with {opaque}\n")
    secrets = api_app.state.services.secrets
    storage = api_app.state.services.storage
    await record_job_log_redaction_context(session, secrets, trial.job_id, [opaque])
    await session.commit()
    real_get = secrets.get

    async def vault_down(ref):
        """Fail as an unreachable vault does."""
        raise OSError("vault unavailable")

    monkeypatch.setattr(secrets, "get", vault_down)
    saved = await save_trial_records(
        session, trial.trial_id, secrets=secrets, storage=storage
    )
    await session.commit()
    assert saved == {"state": "unavailable"}
    marks = list(
        await session.scalars(
            sa.select(TrialRecord).where(TrialRecord.trial_id == trial.trial_id)
        )
    )
    assert [mark.complete for mark in marks] == [False]
    for table in (TrialStep, TrialRecordText, TrialRecordFile):
        left = await session.scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(table.record_id == marks[0].record_id)
        )
        assert left == 0
    assert await trials_missing_records(session, stored_only=True) == [trial.trial_id]

    monkeypatch.setattr(secrets, "get", real_get)
    saved = await save_trial_records(
        session, trial.trial_id, secrets=secrets, storage=storage
    )
    assert saved is not None and saved["state"] == "available"
    record = await _current(session, trial.trial_id)
    text = await session.scalar(
        sa.select(TrialRecordText.text).where(
            TrialRecordText.record_id == record.record_id,
            TrialRecordText.path == f"{TRIAL}/exception.txt",
        )
    )
    assert text is not None and "calling the endpoint" in text
    assert opaque not in text
    rows = list(
        await session.scalars(
            sa.select(TrialRecord).where(TrialRecord.trial_id == trial.trial_id)
        )
    )
    assert [row.complete for row in rows] == [True]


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


async def test_a_copy_its_run_refuses_is_marked_once_and_not_listed_again(
    session, users, tmp_path, api_app, monkeypatch
):
    """Production since 2026-11-15: 4,950 older copies no scrubber can be built for
    were retried at every worker start; the refusal is kept, the older copy stays."""
    secrets = api_app.state.services.secrets
    storage = api_app.state.services.storage
    trial, first_id = await _revoked_capture_trial(session, tmp_path, secrets, storage)
    monkeypatch.setattr(file_scrub, "SCRUB_VERSION", file_scrub.SCRUB_VERSION + 1)
    assert await trials_missing_records(session, stored_only=True) == [trial.trial_id]

    saved = await save_trial_records(
        session, trial.trial_id, secrets=secrets, storage=storage
    )

    assert saved == {"state": "withheld"}
    assert await trials_missing_records(session, stored_only=True) == []
    assert await trials_missing_records(session) == []
    rows = list(
        await session.scalars(
            sa.select(TrialRecord).where(TrialRecord.trial_id == trial.trial_id)
        )
    )
    assert sorted((row.complete, row.refused) for row in rows) == [
        (False, True),
        (True, False),
    ]
    assert first_id in {row.record_id for row in rows}
    kept = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialRecordFile)
        .where(TrialRecordFile.record_id == first_id)
    )
    assert kept
    reader = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    path = f"{TRIAL}/exception.txt"
    assert await recorded_file(session, reader, trial.trial_id, path) is None


async def test_a_refused_copy_is_tried_again_only_when_the_trial_is_regraded(
    session, users, tmp_path, api_app
):
    """Each regrade gets one attempt, and the older complete copy never relists it."""
    secrets = api_app.state.services.secrets
    storage = api_app.state.services.storage
    trial, _first_id = await _revoked_capture_trial(session, tmp_path, secrets, storage)
    for payload in ({"regraded": 1}, {"regraded": 2}):
        current = await session.get(Trial, trial.trial_id, populate_existing=True)
        assert current is not None
        current.harbor_payload = payload
        await session.commit()
        assert await trials_missing_records(session, stored_only=True) == [
            trial.trial_id
        ]

        saved = await save_trial_records(
            session, trial.trial_id, secrets=secrets, storage=storage
        )

        assert saved == {"state": "withheld"}
        assert await trials_missing_records(session, stored_only=True) == []
        assert await _copies(session, trial.trial_id) == 2


@pytest.mark.parametrize(
    ("module", "name"),
    [(trial_records, "RECORD_VERSION"), (file_scrub, "SCRUB_VERSION")],
    ids=["record-version", "scrub-version"],
)
async def test_a_refused_copy_is_tried_again_when_a_version_moves(
    session, users, tmp_path, api_app, monkeypatch, module, name
):
    """A refusal holds only at the versions it was made under: a new extractor or new
    scrub rules list the trial again, and that attempt leaves a mark at the new one."""
    secrets = api_app.state.services.secrets
    storage = api_app.state.services.storage
    trial, _first_id = await _revoked_capture_trial(session, tmp_path, secrets, storage)
    for step in (1, 2):
        monkeypatch.setattr(module, name, getattr(module, name) + step)
        assert await trials_missing_records(session, stored_only=True) == [
            trial.trial_id
        ]

        saved = await save_trial_records(
            session, trial.trial_id, secrets=secrets, storage=storage
        )

        assert saved == {"state": "withheld"}
        assert await trials_missing_records(session, stored_only=True) == []


async def test_a_refused_copy_cannot_also_be_the_complete_one(
    session, users, tmp_path, api_app
):
    """Readers pick a copy by `complete` alone, so the table refuses a row with both."""
    trial, _job = await _local_trial(session, tmp_path)
    trial_id = trial.trial_id
    session.add(
        TrialRecord(
            trial_id=trial_id,
            source_revision="r",
            extractor_version=RECORD_VERSION,
            scrub_version=file_scrub.SCRUB_VERSION,
            complete=True,
            refused=True,
        )
    )

    with pytest.raises(sa.exc.IntegrityError, match="refused_not_complete"):
        await session.commit()
    await session.rollback()


async def test_a_malformed_trajectory_stays_a_file(session, users, tmp_path, api_app):
    """A half-written trajectory leaves no partial steps, and the reader falls back."""
    broken = tmp_path / "broken.json"
    broken.write_text(
        '{"session_id": "s", "steps": [{"step_id": 1, "source": "agent"}, {"step_id": 2'
    )
    trial, _job = await _local_trial(session, tmp_path, steps={"review": broken})
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    assert saved is not None and saved["state"] == "available"
    record = await _current(session, trial.trial_id)
    files = await _files(session, record)
    assert "steps/review/agent/trajectory.json" not in files
    assert "steps/review/verifier/reward.json" in files
    steps = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialStep)
        .where(TrialStep.record_id == record.record_id)
    )
    assert steps == 0


async def test_a_trajectory_that_will_not_parse_records_its_cli_log(
    session, users, tmp_path, api_app
):
    """Grok trial 5a92b9d1's validator step (2026-11-02) held an ATIF no copy can read
    beside its CLI log; the log is then the step's one transcript, so it records."""
    broken = tmp_path / "broken.json"
    broken.write_text('{"session_id": "s", "steps": [{"step_id": 1, "source": "agent"}')
    trial, _job = await _local_trial(session, tmp_path, steps={"review": broken})
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    assert saved is not None and saved["state"] == "available"
    files = await _files(session, await _current(session, trial.trial_id))

    assert "steps/review/agent/trajectory.json" not in files
    assert files[f"steps/review/agent/{AGENT}.txt"].kind == "log"


async def test_a_trajectory_with_its_agent_after_its_steps_stays_a_file(
    session, users, tmp_path, api_app
):
    """Its steps would be outlined with no agent known, so its readers use the file."""
    document = json.loads(CODEX_TRACE.read_text())
    reordered = tmp_path / "reordered.json"
    reordered.write_text(json.dumps({"steps": document.pop("steps"), **document}))
    trial, _job = await _local_trial(session, tmp_path, steps={"review": reordered})
    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    assert saved is not None and saved["state"] == "available"
    record = await _current(session, trial.trial_id)
    assert "steps/review/agent/trajectory.json" not in await _files(session, record)
    steps = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialStep)
        .where(TrialStep.record_id == record.record_id)
    )
    assert steps == 0


async def test_a_purge_mid_copy_ends_the_copy_and_keeps_no_rows(
    session, users, tmp_path, api_app, monkeypatch
):
    """A purge that lands while a copy runs wins: the copy leaves nothing behind."""
    trial, job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    real_write = trial_records.write_batch
    writes: list[bool] = []

    async def purge_before_the_second_write(*args, **kwargs):
        """Commit a purge between the copy's first and second batch."""
        if writes:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(purged_at=datetime.now(UTC))
            )
            await session.commit()
        writes.append(True)
        return await real_write(*args, **kwargs)

    monkeypatch.setattr(trial_records, "write_batch", purge_before_the_second_write)

    saved = await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )

    assert saved is None
    left = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialRecord)
        .where(TrialRecord.trial_id == trial.trial_id)
    )
    assert left == 0


async def _copies(session, trial_id: UUID) -> int:
    """How many records a trial holds, finished or not."""
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialRecord)
        .where(TrialRecord.trial_id == trial_id)
    )
    assert count is not None
    return count


async def test_a_copy_a_newer_one_replaced_stops_without_a_failure(
    session, users, tmp_path, api_app, monkeypatch
):
    """A worker start can pick up a trial whose end-of-run copy is still going."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    storage = api_app.state.services.storage
    real_write = trial_records.write_batch
    writes: list[bool] = []

    async def newer_copy_before_the_second_write(*args, **kwargs):
        """Run a whole second copy between the first copy's batches."""
        if writes:
            monkeypatch.setattr(trial_records, "write_batch", real_write)
            newer = await save_trial_records(
                session,
                trial.trial_id,
                secrets=api_app.state.services.secrets,
                storage=storage,
            )
            assert newer is not None and newer["state"] == "available"
        writes.append(True)
        return await real_write(*args, **kwargs)

    monkeypatch.setattr(
        trial_records, "write_batch", newer_copy_before_the_second_write
    )

    assert (
        await save_trial_records(
            session,
            trial.trial_id,
            secrets=api_app.state.services.secrets,
            storage=storage,
        )
        is None
    )

    await _current(session, trial.trial_id)
    assert await _copies(session, trial.trial_id) == 1


async def test_a_copy_that_seals_second_leaves_the_first_seal_alone(
    session, users, tmp_path, api_app, monkeypatch
):
    """Two copies finishing together keep one record, never neither."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    storage = api_app.state.services.storage
    real_seal = trial_records._seal

    async def another_copy_seals_first(*args):
        """Finish a whole second copy just before this one seals."""
        monkeypatch.setattr(trial_records, "_seal", real_seal)
        won = await save_trial_records(
            session,
            trial.trial_id,
            secrets=api_app.state.services.secrets,
            storage=storage,
        )
        assert won is not None and won["state"] == "available"
        return await real_seal(*args)

    monkeypatch.setattr(trial_records, "_seal", another_copy_seals_first)

    assert await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    ) == {"state": "pending"}

    record = await _current(session, trial.trial_id)
    assert await _files(session, record)
    assert await _copies(session, trial.trial_id) == 1


async def test_rows_scrubbed_under_older_rules_are_not_read(
    session, users, tmp_path, api_app, monkeypatch
):
    """A new scrub rule sends readers to the file until the rows are copied again."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    storage = api_app.state.services.storage
    await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )
    path = f"{TRIAL}/steps/review/agent/trajectory.json"
    reader = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    assert await recorded_file(session, reader, trial.trial_id, path) is not None

    monkeypatch.setattr(file_scrub, "SCRUB_VERSION", file_scrub.SCRUB_VERSION + 1)

    assert await recorded_file(session, reader, trial.trial_id, path) is None
    assert await trials_missing_records(session, stored_only=True) == [trial.trial_id]
    saved = await save_trial_records(
        session, trial.trial_id, secrets=api_app.state.services.secrets, storage=storage
    )
    assert saved is not None and saved["state"] == "available"
    assert await recorded_file(session, reader, trial.trial_id, path) is not None


async def test_a_stranger_reads_no_rows(session, users, tmp_path, api_app):
    """Rows answer to the same rule as the files they came from."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    path = f"{TRIAL}/steps/review/agent/trajectory.json"
    owner = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await recorded_file(session, owner, trial.trial_id, path) is not None
    assert await recorded_file(session, stranger, trial.trial_id, path) is None


async def test_deleting_a_trial_removes_its_records(session, users, tmp_path, api_app):
    """The rows hang off the trial, so its delete takes every copy."""
    trial, _job = await _local_trial(session, tmp_path, steps={"review": CODEX_TRACE})
    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    record_id = (await _current(session, trial.trial_id)).record_id
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial.trial_id))
    await session.commit()
    for table in (TrialRecordFile, TrialStep, TrialRecordText):
        left = await session.scalar(
            sa.select(sa.func.count())
            .select_from(table)
            .where(table.record_id == record_id)
        )
        assert left == 0


async def test_the_backfill_chooses_by_task_and_skips_what_is_current(
    session, users, tmp_path, api_app
):
    """A saved group's tasks choose the trials; a done trial is not listed again."""
    trial, _job = await _local_trial(session, tmp_path)
    assert trial.task_id is not None

    assert await trials_missing_records(session, task_ids=[trial.task_id]) == [
        trial.trial_id
    ]
    assert await trials_missing_records(session, task_ids=[uuid4()]) == []
    assert await trials_missing_records(session, stored_only=True) == []

    await save_trial_records(
        session,
        trial.trial_id,
        secrets=api_app.state.services.secrets,
        storage=api_app.state.services.storage,
    )
    assert await trials_missing_records(session, task_ids=[trial.task_id]) == []
