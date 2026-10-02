"""Signing execution must remain separate from catalog script workers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ge_core.config import RunnerPublicationSettings, TemporalSettings
from ge_orchestrator import main as dataset_main
from ge_orchestrator.runner_image_workflow import (
    RunnerImageWorkflow,
    RunnerPublicationWorkflow,
)


def install_worker(monkeypatch, module, settings):
    """Run an entry point once without connecting or changing process signals."""
    connection = AsyncMock()
    worker = MagicMock()
    worker.return_value.__aenter__ = AsyncMock()
    worker.return_value.__aexit__ = AsyncMock()
    stop = SimpleNamespace(set=MagicMock(), wait=AsyncMock())
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "connect_temporal", connection)
    monkeypatch.setattr(module, "Worker", worker)
    monkeypatch.setattr(module.asyncio, "Event", lambda: stop)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())
    return connection, worker


async def test_catalog_worker_registers_storage_but_no_signing_activity(monkeypatch):
    """Catalog workers retain publication storage without executing trusted builds."""
    settings = SimpleNamespace(
        temporal=TemporalSettings(), runner_publication=RunnerPublicationSettings()
    )
    _, worker = install_worker(monkeypatch, dataset_main, settings)
    monkeypatch.setattr(
        dataset_main,
        "DatasetActivities",
        lambda: SimpleNamespace(all=lambda: ["dataset"]),
    )
    monkeypatch.setattr(
        dataset_main,
        "ImageActivities",
        lambda: SimpleNamespace(all=lambda: ["catalog"]),
    )
    await dataset_main.run()
    registered = worker.call_args.kwargs
    assert RunnerImageWorkflow not in registered["workflows"]
    assert RunnerPublicationWorkflow in registered["workflows"]
    assert registered["activities"] == ["dataset", "catalog"]


async def test_catalog_worker_refuses_private_key_before_connection(
    monkeypatch, tmp_path
):
    """A signing key cannot enter a catalog worker's configured environment."""
    settings = SimpleNamespace(
        temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(
            signing_key_file=tmp_path / "private.pem"
        ),
    )
    connection, worker = install_worker(monkeypatch, dataset_main, settings)
    activities = MagicMock(
        side_effect=AssertionError("catalog instantiated before refusal")
    )
    monkeypatch.setattr(dataset_main, "DatasetActivities", activities)
    with pytest.raises(ValueError, match="signing key"):
        await dataset_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()
    activities.assert_not_called()


def signing_settings(tmp_path, monkeypatch):
    """Configure real private/public fixture files without exposing their bytes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    private = tmp_path / "private.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)
    public = tmp_path / "public.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    settings = SimpleNamespace(
        temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(
            public_key_file=public,
            signing_key_file=private,
            docker_host="ssh://trusted-runner-host",
        ),
    )
    monkeypatch.setattr("ge_core.runner_publications.get_settings", lambda: settings)
    return settings


async def test_runner_worker_registers_only_trusted_build_execution(
    monkeypatch, tmp_path
):
    """The signing worker never registers catalog scripts or receipt storage."""
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    _, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host="catalog-host"),
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )
    await runner_main.run()
    registered = worker.call_args.kwargs
    assert registered["task_queue"] == settings.temporal.runner_image_task_queue
    assert registered["workflows"] == [RunnerImageWorkflow]
    assert registered["activities"] == ["runner"]


@pytest.mark.parametrize(
    "failure",
    [
        "missing_public",
        "missing_private",
        "bad_public",
        "bad_private",
        "wrong_key",
        "mode",
    ],
)
async def test_runner_worker_preflights_real_signing_configuration(
    monkeypatch, tmp_path, failure
):
    """Missing, malformed, mismatched or unsafe keys refuse before connecting."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    config = settings.runner_publication
    if failure == "missing_public":
        config.public_key_file = None
    elif failure == "missing_private":
        config.signing_key_file = None
    elif failure == "bad_public":
        config.public_key_file.write_text("not a PEM")
    elif failure == "bad_private":
        config.signing_key_file.write_text("not a PEM")
    elif failure == "wrong_key":
        config.signing_key_file.write_bytes(
            Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    else:
        config.signing_key_file.chmod(0o644)
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    activities = MagicMock(
        side_effect=AssertionError("activities constructed before preflight")
    )
    monkeypatch.setattr(runner_main, "RunnerImageActivities", activities)
    with pytest.raises(RunnerPublicationConfigurationError, match="configuration"):
        await runner_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()
    activities.assert_not_called()


async def test_runner_worker_refuses_an_explicit_catalog_daemon(monkeypatch, tmp_path):
    """An explicitly shared SSH Docker target is an observable configuration refusal."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.docker_host = "ssh://catalog-host"
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host="catalog-host"),
    )
    with pytest.raises(RunnerPublicationConfigurationError, match="share the catalog"):
        await runner_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()


@pytest.mark.parametrize("catalog_host", [None, ""])
@pytest.mark.parametrize(
    "runner_host", ["ssh://trusted-runner-host", "tcp://trusted-runner-host:2376"]
)
async def test_runner_worker_requires_catalog_identity_for_an_explicit_daemon(
    monkeypatch, tmp_path, catalog_host, runner_host
):
    """Configured Docker cannot bypass separation without catalog input."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.docker_host = runner_host
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host=catalog_host),
    )
    activities = MagicMock(
        side_effect=AssertionError("activities constructed before refusal")
    )
    monkeypatch.setattr(runner_main, "RunnerImageActivities", activities)
    with pytest.raises(
        RunnerPublicationConfigurationError, match="GE_API_IMAGE_BUILD_HOST"
    ):
        await runner_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()
    activities.assert_not_called()


@pytest.mark.parametrize(
    ("runner_host", "catalog_host"),
    [("ssh://trusted-runner-host", "catalog-host")],
)
async def test_runner_worker_accepts_a_distinct_configured_daemon(
    monkeypatch, tmp_path, runner_host, catalog_host
):
    """Configured distinct remote targets still poll."""
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.docker_host = runner_host
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host=catalog_host),
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )
    await runner_main.run()
    connection.assert_awaited_once()
    assert (
        worker.call_args.kwargs["task_queue"]
        == settings.temporal.runner_image_task_queue
    )
    assert worker.call_args.kwargs["activities"] == ["runner"]


@pytest.mark.parametrize(
    "host",
    [
        None,
        "unix:///var/run/docker.sock",
        "tcp://remote:2376",
        "ssh://127.0.0.1",
        "ssh://127.1",
        "ssh://localhost.",
        "ssh://[::ffff:0.0.0.0]",
        "ssh://0",
        "ssh://[::]",
    ],
)
async def test_signing_worker_refuses_a_local_execution_boundary(
    monkeypatch, tmp_path, host
):
    """Selected source cannot execute on the signer host through a local daemon."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.docker_host = host
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host="catalog-host"),
    )
    activities = MagicMock(
        side_effect=AssertionError("source constructed before refusal")
    )
    monkeypatch.setattr(runner_main, "RunnerImageActivities", activities)
    with pytest.raises(
        RunnerPublicationConfigurationError, match="separate remote SSH"
    ):
        await runner_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()

    activities.assert_not_called()


async def test_publisher_template_configures_distinct_hosts_for_startup(
    monkeypatch, tmp_path
):
    """The publisher-layer template supplies both separation inputs before polling."""
    from pathlib import Path

    from dotenv import dotenv_values

    from ge_orchestrator import runner_main

    template = Path(__file__).resolve().parents[3] / "infra/runner-builder/env.example"
    values = dotenv_values(template)
    runner_host = values["GE_RUNNER_PUBLICATION__DOCKER_HOST"]
    catalog_host = values["GE_API_IMAGE_BUILD_HOST"]
    assert runner_host == "ssh://ge-runner-build@trusted-runner-build-host"
    assert catalog_host == "ge-catalog-build@catalog-build-host"
    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.docker_host = runner_host
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        runner_main,
        "get_api_settings",
        lambda: SimpleNamespace(image_build_host=catalog_host),
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )
    await runner_main.run()
    connection.assert_awaited_once()
    assert worker.call_args.kwargs["activities"] == ["runner"]
