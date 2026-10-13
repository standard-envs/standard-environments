"""Retained-job CLI paths share configured catalog credentials and refresh policy."""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from ge_api import cli
from ge_api.services.cli_run_artifacts import CliRunInventory
from ge_core.config import Settings
from ge_core.models.credential import CredentialProvider
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("command", ["job", "cli-runs"])
async def test_cli_ingest_catalog_uses_configured_keys_and_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """Both CLI constructors retain the operator's credential-less lookup policy."""
    api_settings = cli.get_api_settings().model_copy(
        update={
            "catalog_keys": {CredentialProvider.OPENAI: SecretStr("catalog-test-key")},
            "catalog_refresh_seconds": 47,
        }
    )
    monkeypatch.setattr(cli, "get_api_settings", lambda: api_settings)
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(data_dir=tmp_path))
    factory = cli.build_model_catalog_service
    reached: dict = {}

    def catalogs(*args, **kwargs):
        """Construct the real catalog while recording its configured refresh period."""
        reached.update(kwargs)
        built = factory(*args, **kwargs)
        reached["platform_key_available"] = built.has_platform_key("openai")
        return built

    @asynccontextmanager
    async def scope():
        """Keep this constructor regression independent of database ingestion."""
        yield object()

    async def admin(*args):
        """Return the same admin identity required by both CLI import paths."""
        return Principal(user_id="dev-admin", role=Role.ADMIN)

    async def ingest(*args, **kwargs):
        """Accept the catalog passed to retained-job ingestion without writes."""
        assert kwargs["model_catalogs"].has_platform_key("openai")
        return SimpleNamespace(failed=())

    monkeypatch.setattr(cli, "build_model_catalog_service", catalogs)
    monkeypatch.setattr(cli, "build_object_storage", lambda settings: object())
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "_ensure_user", admin)
    monkeypatch.setattr(cli, "_cli_run_principal", admin)
    monkeypatch.setattr(cli, "ingest_job", ingest)
    monkeypatch.setattr(cli, "_print_job_report", lambda report: None)
    monkeypatch.setattr(
        cli, "inventory_cli_runs", lambda *a, **k: CliRunInventory((), ())
    )
    argv = (
        ["job", str(tmp_path / "job")]
        if command == "job"
        else [
            "cli-runs",
            str(tmp_path / "catalog"),
            "--jobs-root",
            str(tmp_path / "jobs"),
            "--report",
            str(tmp_path / "report.json"),
            "--apply",
        ]
    )
    args = cli.build_parser().parse_args(argv)

    result = await (cli._run_job(args) if command == "job" else cli._run_cli_runs(args))

    assert result == 0
    assert reached["platform_key_available"] is True
    assert reached["catalog_refresh_seconds"] == 47
