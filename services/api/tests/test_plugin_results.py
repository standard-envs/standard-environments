"""Filing a plugin run's report: the trial's shipped report folder becomes the
analysis by digest, or the analysis records why there is none."""

from __future__ import annotations

import shutil
from pathlib import Path

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import Analysis, JobProviderPhase, JobSubmission, TrialReward
from ge_api.services.analyses import read_analysis_tree
from ge_api.services.plugin_results import file_plugin_run
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import PLUGIN_RUN_CONFIG_KEY

REPO = Path(__file__).resolve().parents[3]
PLUGINS = REPO / "packages" / "plugins"
REPORT = {
    "SUMMARY.md": b"# Run analysis\n",
    "results.csv": b"task,outcome\nwidget,failed\n",
    "sections/coding/tasks/widget.md": b"# widget\n",
}


async def _finished_run(
    session,
    tmp_path: Path,
    *,
    report: dict[str, bytes],
    status: RunStatus = RunStatus.SUCCEEDED,
    error: str | None = None,
    reward: float | None = 1.0,
):
    """A run whose trial left *report* where Harbor puts an `/app/analysis` artifact,
    shipped as `gcp_batch` ships a grader phase, with its queued analysis."""
    from test_trial_artifacts_api import RUNNER, _run, _task

    task = await _task(
        session, name=f"analysis-{tmp_path.name}", visibility=TaskVisibility.PRIVATE
    )
    trial = await _run(session, tmp_path, task=task, submitted_by=RUNNER)
    job = await session.get(JobSubmission, trial.job_id)
    assert job is not None and job.output_dir is not None
    local_output = Path(job.output_dir)
    folder = local_output / trial.trial_name / "artifacts" / "app" / "analysis"
    for path, data in {**report, "raw/job/widget/a/agent/trace.json": b"{}"}.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(data)
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")
    shipped = await lane_bucket.put_dir_layered(local_output.parent.parent)
    job.kind = "plugin_run"
    job.status = status
    job.last_error = error
    job.environment = "gcpbatch"
    job.harbor_job_config = {
        PLUGIN_RUN_CONFIG_KEY: {"plugin": "run-analysis", "version": "0.3.0"}
    }
    job.output_dir = str(tmp_path / "never-on-this-host" / "grader" / "jobs" / "x")
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase="grader",
            provider="gcpbatch",
            external_job_name="ge-grader",
            output_digest=shipped.digest,
        )
    )
    analysis = Analysis(
        target_kind=AnalysisTarget.JOBS,
        producer="run-analysis@0.3.0",
        submitted_by=RUNNER,
        status=AnalysisStatus.QUEUED,
        job_id=job.job_id,
    )
    session.add(analysis)
    if reward is not None:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=reward,
                status="scored",
            )
        )
    await session.commit()
    shutil.rmtree(local_output.parent.parent)

    async def lane_outputs(job, phase: str):
        """The job's lane bucket."""
        return lane_bucket

    return job, analysis, lane_outputs


async def _file(session, api_app, job, lane_outputs):
    """File *job* the way the worker does when it ends."""
    return await file_plugin_run(
        session,
        api_app.state.services.storage,
        job,
        run_status=RunStatus(job.status),
        run_error=job.last_error,
        plugins_root=PLUGINS,
        lane_output_storage=lane_outputs,
    )


async def test_a_succeeded_run_files_its_report_and_leaves_the_downloads(
    session, users, tmp_path: Path, api_app
) -> None:
    """The report's files land on the analysis by path; the plugin's raw/ does not."""
    job, analysis, lane_outputs = await _finished_run(session, tmp_path, report=REPORT)

    await _file(session, api_app, job, lane_outputs)

    entries = await read_analysis_tree(api_app.state.services.storage, analysis)
    files = {entry.path for entry in entries if not entry.directory}
    assert analysis.status == AnalysisStatus.READY
    assert files == set(REPORT)
    assert analysis.file_count == len(REPORT)


async def test_a_run_without_its_report_fails_naming_it(
    session, users, tmp_path: Path, api_app
) -> None:
    """A run that succeeded without writing the report folder is a failed analysis."""
    job, analysis, lane_outputs = await _finished_run(session, tmp_path, report={})

    await _file(session, api_app, job, lane_outputs)

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "report folder missing",
    )


async def test_a_report_without_its_summary_or_past_a_files_limit_fails(
    session, users, tmp_path: Path, api_app
) -> None:
    """The upload's limits hold for a filed report: SUMMARY.md, and 2 MiB a file."""
    job, analysis, lanes = await _finished_run(
        session,
        tmp_path / "big",
        report={**REPORT, "results.csv": b"x" * (2 * 1024 * 1024 + 1)},
    )
    bare_job, bare, bare_lanes = await _finished_run(
        session, tmp_path / "bare", report={"results.csv": b"a\n"}
    )

    await _file(session, api_app, job, lanes)
    await _file(session, api_app, bare_job, bare_lanes)

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "a report file is past the 2 MiB a reader can open",
    )
    assert (bare.status, bare.error) == (
        AnalysisStatus.FAILED,
        "the report has no SUMMARY.md",
    )


async def test_failed_and_cancelled_runs_are_recorded_as_such(
    session, users, tmp_path: Path, api_app
) -> None:
    """A failed run's error becomes the analysis's; a cancelled run's is cancelled."""
    failed_job, failed, lanes = await _finished_run(
        session,
        tmp_path / "failed",
        report=REPORT,
        status=RunStatus.FAILED,
        error="agent timed out",
    )
    cancelled_job, cancelled, more_lanes = await _finished_run(
        session, tmp_path / "cancelled", report=REPORT, status=RunStatus.CANCELLED
    )

    await _file(session, api_app, failed_job, lanes)
    await _file(session, api_app, cancelled_job, more_lanes)

    assert (failed.status, failed.error) == (AnalysisStatus.FAILED, "agent timed out")
    assert cancelled.status == AnalysisStatus.CANCELLED
    assert failed.manifest_digest is None and cancelled.manifest_digest is None


async def test_a_redelivered_end_leaves_the_first_record(
    session, users, tmp_path: Path, api_app
) -> None:
    """Filing runs once: a second call after the job is relabelled changes nothing."""
    job, analysis, lane_outputs = await _finished_run(session, tmp_path, report=REPORT)
    await _file(session, api_app, job, lane_outputs)
    digest = analysis.manifest_digest
    job.status = RunStatus.FAILED

    await _file(session, api_app, job, lane_outputs)

    assert (analysis.status, analysis.manifest_digest) == (AnalysisStatus.READY, digest)


async def test_a_report_holding_a_credential_fails_unpublished(
    session, users, tmp_path: Path, api_app
) -> None:
    """A filed report passes the byte check an uploaded one does, so a key the agent
    echoed into it never reaches the analysis's readers."""
    leaked = b"ANTHROPIC_API_KEY=sk-ant-api03-" + b"A9x_Kd3Qw8Ex2mZ" * 6 + b"\n"
    job, analysis, lanes = await _finished_run(
        session, tmp_path, report={**REPORT, "SUMMARY.md": b"# Summary\n\n" + leaked}
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.manifest_digest is None
    assert analysis.error is not None and "SUMMARY.md" in analysis.error


async def test_a_scan_that_runs_out_of_time_fails_the_analysis(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """Any refusal from the byte check ends the analysis failed; none escapes filing
    and leaves it queued."""
    from ge_api.services import plugin_results
    from ge_api.services.upload_secrets import UploadRefused

    async def spent(storage, entries):  # noqa: ANN001, ANN202
        """The scan's time budget runs out."""
        raise UploadRefused("the credential check ran out of time")

    monkeypatch.setattr(plugin_results, "check_written_files", spent)
    job, analysis, lanes = await _finished_run(session, tmp_path, report=REPORT)

    await _file(session, api_app, job, lanes)

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "the credential check ran out of time",
    )


async def test_a_report_past_the_total_limit_is_refused_before_it_is_read(
    session, users, tmp_path: Path, api_app, monkeypatch
) -> None:
    """The 64 MiB total is checked on the stored sizes before any byte is copied or
    scanned, so the check never reads more than an analysis may hold."""
    from ge_api.services import plugin_results

    scanned: list[object] = []

    async def scan(storage, entries):  # noqa: ANN001, ANN202
        """Record that the scan ran."""
        scanned.append(entries)

    monkeypatch.setattr(plugin_results, "check_written_files", scan)
    monkeypatch.setattr(plugin_results, "MAX_ANALYSIS_UNPACKED_BYTES", 10)
    job, analysis, lanes = await _finished_run(session, tmp_path, report=REPORT)

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and "64 MiB" in analysis.error
    assert scanned == []


LEAKED_KEY = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2mZ" * 6


async def test_a_summary_that_cannot_be_read_fails_the_analysis(
    session, users, tmp_path: Path, api_app
) -> None:
    """The entry file passes the read an uploaded one does, so a ready analysis never
    links to a summary its page cannot open."""
    job, analysis, lanes = await _finished_run(
        session, tmp_path, report={**REPORT, "SUMMARY.md": b"\xff\xfe\x00 binary"}
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.manifest_digest is None


async def test_a_credential_in_a_report_path_fails_the_analysis(
    session, users, tmp_path: Path, api_app
) -> None:
    """Path names are checked as well as bytes, and the refusal never repeats them."""
    job, analysis, lanes = await _finished_run(
        session,
        tmp_path,
        report={**REPORT, f"sections/{LEAKED_KEY}/proof.md": b"# proof\n"},
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_failed_run_error_holding_a_credential_is_withheld(
    session, users, tmp_path: Path, api_app
) -> None:
    """A round analysis's error is readable by every signed-in user, so one that looks
    like it holds a credential is replaced; any other error is kept as it was."""
    job, analysis, lanes = await _finished_run(
        session,
        tmp_path,
        report=REPORT,
        status=RunStatus.FAILED,
        error=f"agent exited: ANTHROPIC_API_KEY={LEAKED_KEY}",
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_refusal_naming_a_key_shaped_path_is_withheld(
    session, users, tmp_path: Path, api_app
) -> None:
    """A size refusal names its file, so the message itself passes the key check
    before it lands on an analysis every signed-in user may read."""
    job, analysis, lanes = await _finished_run(
        session,
        tmp_path,
        report={**REPORT, f"sections/{LEAKED_KEY}.md": b"x" * (2 * 1024 * 1024 + 1)},
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.error is not None and LEAKED_KEY not in analysis.error


async def test_a_run_whose_final_check_failed_files_no_report(
    session, users, tmp_path: Path, api_app
) -> None:
    """The verifier scores 0 when the plugin's own final check rejected the report (no
    `/app/output.txt`); the run still ends succeeded, so filing reads that score."""
    job, analysis, lanes = await _finished_run(
        session, tmp_path, report=REPORT, reward=0.0
    )

    await _file(session, api_app, job, lanes)

    assert analysis.status == AnalysisStatus.FAILED
    assert analysis.manifest_digest is None


async def test_a_draft_left_in_the_report_folder_is_not_published(
    session, users, tmp_path: Path, api_app
) -> None:
    """The manifest's `omit_prefixes` keep unfinished drafts out, as the CLI publisher
    does, so the app never shows a page the final check did not read."""
    job, analysis, lane_outputs = await _finished_run(
        session,
        tmp_path,
        report={**REPORT, "sections/coding/tasks/draft-widget.md": b"# half\n"},
    )

    await _file(session, api_app, job, lane_outputs)

    entries = await read_analysis_tree(api_app.state.services.storage, analysis)
    files = {entry.path for entry in entries if not entry.directory}
    assert analysis.status == AnalysisStatus.READY
    assert files == set(REPORT)
