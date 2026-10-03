"""Operator Batch reconciliation does not depend on application login providers."""

from contextlib import asynccontextmanager

import ge_api.cli as api_cli
from ge_api.db.tables import JobSubmission
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, ReconcileReport
from ge_core.config import GcpBatchSettings, IdentitySettings, Settings
from ge_core.ports.runner import RunStatus


async def test_oidc_operator_reconcile_filters_jobs_and_reports_cleanup(
    session, monkeypatch, tmp_path, capsys
):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        identity=IdentitySettings(backend="oidc"),
        gcpbatch=GcpBatchSettings(
            project="synthetic-project",
            region="us-central1",
            bucket="synthetic-bucket",
            runner_service_account="runner@synthetic-project.iam.gserviceaccount.com",
            runner_image="registry.example/runner:synthetic",
            worker_service_account="ge-batch-worker@synthetic-project.iam.gserviceaccount.com",
        ),
    )
    pending = JobSubmission(environment="gcpbatch", status=RunStatus.PENDING)
    running = JobSubmission(environment="gcpbatch", status=RunStatus.RUNNING)
    terminal = JobSubmission(environment="gcpbatch", status=RunStatus.SUCCEEDED)
    local = JobSubmission(environment="docker", status=RunStatus.RUNNING)
    session.add_all([pending, running, terminal, local])
    await session.flush()

    @asynccontextmanager
    async def scope():
        yield session

    async def synthetic_reconcile(self, active, known):
        assert set(active) == {pending.job_id, running.job_id}
        assert set(known) == {pending.job_id, running.job_id, terminal.job_id}
        return ReconcileReport(
            foreign_jobs=["foreign-job"],
            kept_jobs=["kept-job"],
            deleted_jobs=["deleted-job"],
            deleted_secrets=["deleted-secret"],
        )

    monkeypatch.setattr(api_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(GcpBatchRunner, "reconcile", synthetic_reconcile)
    args = api_cli.build_parser().parse_args(["gcpbatch", "reconcile"])
    assert await api_cli._run_gcpbatch_reconcile(args) == 0
    output = capsys.readouterr()
    assert output.err == ""
    assert output.out.splitlines() == [
        "active jobs       2",
        "foreign jobs      1",
        "kept jobs         1",
        "deleted jobs      1",
        "  deleted-job",
        "deleted secrets   1",
        "  deleted-secret",
    ]


async def test_unconfigured_oidc_reconcile_reports_missing_names_without_database(
    monkeypatch, tmp_path, capsys
):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        identity=IdentitySettings(backend="oidc"),
        gcpbatch=GcpBatchSettings(),
    )

    def unexpected_database():
        raise AssertionError("unconfigured reconciliation must not open the database")

    monkeypatch.setattr(api_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(api_cli, "session_scope", unexpected_database)
    args = api_cli.build_parser().parse_args(["gcpbatch", "reconcile"])
    assert await api_cli._run_gcpbatch_reconcile(args) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        "error: gcpbatch is not configured here: "
        + ", ".join(settings.gcpbatch.missing())
        + "\n"
    )
