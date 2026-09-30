"""AWS configuration refusals precede readiness probes and sandbox work."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_lanes import _awsbatch_reasons
from ge_api.services.sandbox import resolve_aws_sandbox
from ge_core.adapters.aws_batch_runner import AwsBatchRunner
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.models.review import ReviewState


async def test_invalid_aws_readiness_and_submit_refuse_before_any_io(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        awsbatch={"enabled": True, "regions": [{"images": {"alias": "secret-token"}}]},
    )
    services = build_services(settings)
    session = AsyncMock()
    reasons = await _awsbatch_reasons(services, session)
    assert "AWS Batch configuration is invalid" in str(reasons)
    task = SimpleNamespace(
        task_id=uuid4(), state=ReviewState.ACCEPTED, archive_digest="sha256:" + "a" * 64
    )
    storage = Mock()
    with pytest.raises(
        JobSubmissionRefused, match="AWS Batch configuration is invalid"
    ) as exc:
        await resolve_aws_sandbox(
            settings=settings,
            storage=storage,
            task=task,
            gateway=None,
            session=session,
        )
    assert "secret-token" not in str(exc.value)
    assert storage.mock_calls == []
    assert session.mock_calls == []


async def test_direct_aws_runner_refuses_invalid_configuration_before_cloud_work(
    tmp_path,
):
    settings = Settings(
        _env_file=None, awsbatch={"enabled": True, "api_concurrency": "secret-token"}
    )
    clients = Mock(settings=settings.awsbatch)
    storage = Mock()
    journal = Mock()
    runner = AwsBatchRunner(
        tmp_path,
        settings=settings.awsbatch,
        storage=storage,
        clients=clients,
        journal=journal,
    )
    spec = SimpleNamespace(environment_kwargs={}, job_id=uuid4())
    with pytest.raises(ValueError, match="AWS Batch configuration is invalid"):
        await runner.submit(spec)
    assert clients.mock_calls == []
    assert storage.mock_calls == []
    assert journal.mock_calls == []


@pytest.mark.parametrize("enabled", [True, False])
async def test_api_lifespan_serves_health_with_invalid_aws_estate(
    tmp_path, monkeypatch, enabled
):
    import json

    from httpx import ASGITransport, AsyncClient

    import ge_api.main as main
    from ge_api.settings import ApiSettings

    monkeypatch.setenv(
        "GE_AWSBATCH",
        json.dumps(
            {"enabled": enabled, "regions": [{"images": {"alias": "secret-token"}}]}
        ),
    )
    monkeypatch.setattr(
        main, "get_settings", lambda: Settings(_env_file=None, data_dir=tmp_path)
    )
    monkeypatch.setattr(
        main,
        "TaskShareAuthorizationListener",
        lambda *args, **kwargs: SimpleNamespace(start=AsyncMock(), close=AsyncMock()),
    )
    monkeypatch.setattr(main, "schedule_platform_catalog_warm", lambda catalogs: [])
    app = main.create_app(
        ApiSettings(_env_file=None, database_url="postgresql+asyncpg://ge@/ge")
    )
    async with main.lifespan(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert app.state.services.runner_for("docker") is not None
        assert app.state.services.runner_for("awsbatch") is None
