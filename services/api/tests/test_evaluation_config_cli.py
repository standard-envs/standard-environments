from contextlib import asynccontextmanager
from uuid import uuid4

import pytest

from ge_api import cli
from ge_api.services.evaluation_config_backfill import EvaluationConfigBackfillReport
from ge_core.config import GcpBatchSettings, Settings
from ge_core.gcp_batch.manifest import InstalledTeamOperator


async def test_evaluation_config_backfill_uses_bounded_default_and_forwards_args(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, object] = {}
    session = object()

    @asynccontextmanager
    async def scope():
        yield session

    async def backfill(actual_session, **kwargs):
        seen["session"] = actual_session
        seen.update(kwargs)
        return EvaluationConfigBackfillReport(
            considered=1,
            unresolved=1,
            unresolved_trial_ids=[uuid4()],
            unresolved_reasons={"cli_version_missing": 1},
        )

    monkeypatch.setattr(cli, "session_scope", scope)
    operator = {
        "contract_id": str(uuid4()),
        "image": "registry.example/operator@sha256:" + "d" * 64,
        "agent": "example:Agent",
        "environment": "example:Environment",
        "verifier": "example:Verifier",
    }
    settings = Settings(gcpbatch=GcpBatchSettings(team_operator=operator))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "backfill_evaluation_configs", backfill)
    args = cli.build_parser().parse_args(["evaluation-config-backfill", "--dry-run"])

    assert await cli._run_evaluation_config_backfill(args) == 0
    assert seen == {
        "session": session,
        "limit": 500,
        "job_id": None,
        "dry_run": True,
        "after": None,
        "installed": InstalledTeamOperator.model_validate(operator),
    }
    output = capsys.readouterr().out
    assert "would project=0 unresolved=1 raced=0" in output
    assert "unresolved because cli_version_missing: 1" in output


async def test_evaluation_config_backfill_rejects_zero_before_opening_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden():
        pytest.fail("invalid limit opened a database session")

    monkeypatch.setattr(cli, "session_scope", forbidden)
    args = cli.build_parser().parse_args(["evaluation-config-backfill", "--limit", "0"])

    assert await cli._run_evaluation_config_backfill(args) == 2


async def test_evaluation_config_backfill_reselects_old_proxy_model_names() -> None:
    """A record stored as `proxy-agent/<provider>/<model>` is re-proven under the rule
    that keeps the model's own name, alongside the empty and misstamped ones."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    session = AsyncMock()
    session.scalars.return_value = []
    await backfill_evaluation_configs(session, dry_run=True)
    query = session.scalars.await_args.args[0]
    where = str(
        query.whereclause.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert (
        "(trials.evaluation_config ->> 'model_provider') = 'api-proxy' AND "
        "(((trials.evaluation_config ->> 'model_name')) LIKE 'proxy-' || '%%'"
    ) in where
