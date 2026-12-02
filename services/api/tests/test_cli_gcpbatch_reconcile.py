"""Operator Batch reconciliation does not depend on application login providers."""

from contextlib import asynccontextmanager

import ge_api.cli as api_cli
from ge_api.db.tables import JobSubmission
from ge_core.adapters.gcp_batch_runner import GcpBatchRunner, ReconcileReport
from ge_core.config import GcpBatchSettings, IdentitySettings, Settings
from ge_core.ports.runner import RunStatus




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
