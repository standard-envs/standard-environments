"""A `plugin_run` job through the worker: at launch its target is recorded and the
plugin's skill published with those inputs inside; at its end the analysis is filed."""

from __future__ import annotations

import json

from harbor_fixtures import job_result
from test_job_submission import CONTRIBUTOR, FakeRunner, make_service

from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
from ge_api.db.tables import Analysis, JobSubmission, PluginSettings, User
from ge_api.services.analyses import target_spec
from ge_api.services.credentials import register_credential
from ge_api.services.plugin_runs import launch_plugin_run
from ge_core.bundle import materialise_bundle, skill_reference_parts
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import PLUGIN_RUN_CONFIG_KEY
from ge_worker.testing import drive


async def _launched(session, bundle_storage, tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    """A run-analysis launch over one finished job on the caller's own credential;
    returns the worker service, its runner, the analysis and the source job."""

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    async def sandbox(selection, **_):  # noqa: ANN001, ANN202
        """The lane's admission; the docker lane stands in for gcpbatch here."""
        return "docker", {}

    # The live model catalog and the lane's image admission are the jobs suites'.
    monkeypatch.setattr(
        "ge_api.services.plugin_runs.validate_models_for_selected_credential", admit
    )
    monkeypatch.setattr("ge_api.services.plugin_runs.resolve_sandbox", sandbox)
    source = JobSubmission(
        harbor_job_config={},
        submitted_by=CONTRIBUTOR.user_id,
        status=RunStatus.SUCCEEDED,
    )
    session.add(source)
    runner = FakeRunner(job_result([]))
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id=CONTRIBUTOR.user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="analysis",
        secret="sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3,
        salt="plugin-run-test",
    )
    session.add(
        PluginSettings(
            plugin="run-analysis",
            launch=PluginLaunch.EVERYONE,
            agent="claude-code",
            model="claude-sonnet-5-5",
            credential_id=credential.credential_id,
        )
    )
    await session.flush()
    analysis = await launch_plugin_run(
        session,
        bundle_storage,
        service._services.settings,
        target_spec(round_id=None, group_id=None, job_ids=[source.job_id]),
        CONTRIBUTOR,
        "run-analysis",
        meter=service._services.meter,
        tokens_per_trial=100_000,
        usd_per_million_tokens=15.0,
        catalogs=None,
        secrets=service._services.secrets,
        live_probe=False,
    )
    await session.commit()

    return service, runner, analysis, source


async def test_launch_publishes_the_recorded_inputs_and_the_end_files_the_analysis(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The submitted agent names the plugin's skill, whose inputs hold the target's
    recorded responses; a run that left no trial ends its analysis failed."""
    service, runner, analysis, source = await _launched(
        session, bundle_storage, tmp_path, monkeypatch
    )
    analysis_id = analysis.analysis_id

    await drive(service)

    assert len(runner.submissions) == 1
    job = await session.get(JobSubmission, analysis.job_id, populate_existing=True)
    assert job is not None
    # The row keeps the CAS reference; a local lane's submission names its local copy.
    (agent,) = job.harbor_job_config["agents"]
    (reference,) = agent["skills"]
    parts = skill_reference_parts(reference)
    assert parts is not None and parts[1] == "analyze-runs"
    root = await materialise_bundle(bundle_storage, parts[0], tmp_path / "skill")
    inputs = root / "analyze-runs" / "inputs"
    recorded = json.loads((inputs / "responses.json").read_text())
    assert recorded[f"/jobs/{source.job_id}"]["job_id"] == str(source.job_id)
    assert (root / "analyze-runs" / "SKILL.md").is_file()
    row = await session.get(Analysis, analysis_id, populate_existing=True)
    assert row is not None
    assert (row.status, row.error) == (
        AnalysisStatus.FAILED,
        "the run recorded no trial",
    )


async def test_a_launch_refused_before_harbor_starts_fails_its_analysis(
    session, users, bundle_storage, tmp_path
) -> None:
    """A run the worker ends through the store, not the terminal path, still ends
    its analysis, with the job's error."""
    from ge_worker import store

    source = JobSubmission(
        harbor_job_config={},
        submitted_by=CONTRIBUTOR.user_id,
        status=RunStatus.SUCCEEDED,
    )
    run = JobSubmission(
        kind="plugin_run",
        harbor_job_config={},
        submitted_by=CONTRIBUTOR.user_id,
        status=RunStatus.RUNNING,
        attempts=1,
    )
    session.add_all([source, run])
    await session.flush()
    analysis = Analysis(
        target_kind="jobs",
        producer="run-analysis@0.3.0",
        submitted_by=CONTRIBUTOR.user_id,
        status=AnalysisStatus.QUEUED,
        job_id=run.job_id,
    )
    session.add(analysis)
    await session.flush()

    await store.fail_unstarted_launch(session, run, error="owner suspended")

    assert (analysis.status, analysis.error) == (
        AnalysisStatus.FAILED,
        "owner suspended",
    )


async def test_a_launch_cancelled_before_its_claim_ends_cancelled(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """R12: Cancel before the worker claims the run: nothing launches, and the
    analysis ends cancelled rather than staying queued."""
    from ge_api.services.jobs import request_job_cancellation

    service, runner, analysis, _ = await _launched(
        session, bundle_storage, tmp_path, monkeypatch
    )
    job = await session.get(JobSubmission, analysis.job_id)
    assert job is not None
    await request_job_cancellation(session, job)

    await drive(service)

    row = await session.get(Analysis, analysis.analysis_id, populate_existing=True)
    assert runner.submissions == []
    assert row is not None and row.status == AnalysisStatus.CANCELLED


async def test_a_launch_queued_before_a_plugin_update_names_the_version_it_ran(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """A deploy between the click and the claim ships a newer plugin; the job runs the
    shipped one, and its analysis and config name that version, not the clicked one."""
    service, runner, analysis, _ = await _launched(
        session, bundle_storage, tmp_path, monkeypatch
    )
    job = await session.get(JobSubmission, analysis.job_id)
    assert job is not None
    shipped = job.harbor_job_config[PLUGIN_RUN_CONFIG_KEY]["version"]
    job.harbor_job_config = {
        **job.harbor_job_config,
        PLUGIN_RUN_CONFIG_KEY: {"plugin": "run-analysis", "version": "0.0.1"},
    }
    analysis.producer = "run-analysis@0.0.1"
    await session.commit()

    await drive(service)

    row = await session.get(Analysis, analysis.analysis_id, populate_existing=True)
    ran = await session.get(JobSubmission, analysis.job_id, populate_existing=True)
    assert row is not None and row.producer == f"run-analysis@{shipped}"
    assert ran is not None
    assert ran.harbor_job_config[PLUGIN_RUN_CONFIG_KEY]["version"] == shipped


async def test_a_launcher_suspended_before_the_claim_stops_the_run(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The run is billed to the admin who owns the credential, but a launcher who is
    suspended after clicking stops it as a suspended owner would: nothing launches."""
    service, runner, analysis, _ = await _launched(
        session, bundle_storage, tmp_path, monkeypatch
    )
    job = await session.get(JobSubmission, analysis.job_id)
    launcher = await session.get(User, CONTRIBUTOR.user_id)
    assert job is not None and launcher is not None
    job.submitted_by = "dev-admin"
    launcher.is_active = False
    await session.commit()

    await drive(service)

    row = await session.get(Analysis, analysis.analysis_id, populate_existing=True)
    assert runner.submissions == []
    assert row is not None and row.status == AnalysisStatus.FAILED
    assert row.error is not None and "suspended" in row.error


async def test_a_run_that_scored_files_its_report_through_the_worker(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The worker hands a scored run's status and its lane opener to filing, so the
    analysis ends ready with the report the agent left under `/app/analysis`."""
    from harbor_fixtures import trial_result

    from ge_api.db.tables import JobProviderPhase
    from ge_api.services import plugin_results
    from ge_core.adapters.local_storage import LocalFileStorage

    trial = trial_result(verifier_result={"rewards": {"reward": 1.0}})
    lane_bucket = LocalFileStorage(tmp_path / "lane-bucket")

    service, runner, analysis, _ = await _launched(
        session, bundle_storage, tmp_path, monkeypatch
    )
    runner.result = job_result([trial])
    real_file = plugin_results.file_plugin_run

    async def shipped_then_filed(session, storage, job, **kwargs):  # noqa: ANN001, ANN202
        """GCP Batch ships the grader phase before the end; the docker fake does not."""
        shipped_root = tmp_path / "shipped"
        trial_dir = shipped_root / "jobs" / str(job.job_id) / trial["trial_name"]
        folder = trial_dir / "artifacts" / "app" / "analysis"
        for path, data in {
            "SUMMARY.md": b"# Run analysis\n",
            "results.csv": b"task,outcome\nwidget,failed\n",
            "sections/coding/tasks/widget.md": b"# widget\n",
        }.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_bytes(data)
        shipped = await lane_bucket.put_dir_layered(shipped_root)
        job.environment = "gcpbatch"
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
        await session.flush()
        return await real_file(session, storage, job, **kwargs)

    async def lane_outputs(job, phase: str):  # noqa: ANN001, ANN202
        """The run's lane bucket."""
        return lane_bucket

    monkeypatch.setattr("ge_worker.service.file_plugin_run", shipped_then_filed)
    monkeypatch.setattr(service, "_lane_output_storage", lane_outputs)

    await drive(service)

    row = await session.get(Analysis, analysis.analysis_id, populate_existing=True)
    assert row is not None
    assert (row.status, row.error) == (AnalysisStatus.READY, None)
    assert row.manifest_digest is not None
