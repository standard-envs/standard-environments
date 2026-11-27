"""Signing execution must remain separate from catalog script workers."""

import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ge_api.db import background
from ge_api.services import score_drain
from ge_api.temporal_client import WORKFLOW_RUNNER
from ge_core.config import (
    RunnerCloudBuildSettings,
    RunnerPublicationSettings,
    TemporalSettings,
)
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
    if hasattr(module, "ask_owed_beside"):
        monkeypatch.setattr(module, "get_sessionmaker", lambda: "sessions")
        monkeypatch.setattr(module, "ask_owed_beside", MagicMock())
    if hasattr(module, "ask_waiting_beside"):
        monkeypatch.setattr(module, "ask_waiting_beside", MagicMock())
    if hasattr(module, "ask_marked_beside"):
        monkeypatch.setattr(module, "ask_marked_beside", MagicMock())
    if hasattr(module, "build_events"):
        consumer = MagicMock()

        async def enter_events():
            """Preflight must run before any Temporal connection or worker starts."""
            connection.assert_not_awaited()
            worker.assert_not_called()

        consumer.return_value.__aenter__ = AsyncMock(side_effect=enter_events)
        consumer.return_value.__aexit__ = AsyncMock(return_value=False)
        monkeypatch.setattr(module.build_events, "consume", consumer)
    monkeypatch.setattr(module.asyncio, "Event", lambda: stop)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())
    return connection, worker


async def test_catalog_worker_registers_storage_but_no_signing_activity(monkeypatch):
    """Catalog workers retain publication storage without executing trusted builds."""
    settings = SimpleNamespace(
        temporal=TemporalSettings(),
        job_temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(),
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
    assert registered["workflow_runner"] is WORKFLOW_RUNNER


async def test_catalog_worker_names_its_after_commit_starters_while_it_serves(
    monkeypatch,
):
    """A publish's commit leaves a bulk score change to the drain, which only a
    process with a drain starter can ask for; stopping clears the starters."""
    settings = SimpleNamespace(
        temporal=TemporalSettings(),
        job_temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(),
    )
    install_worker(monkeypatch, dataset_main, settings)
    monkeypatch.setattr(
        dataset_main, "DatasetActivities", lambda: SimpleNamespace(all=list)
    )
    monkeypatch.setattr(
        dataset_main, "ImageActivities", lambda: SimpleNamespace(all=list)
    )
    owed, waiting, marked = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(dataset_main, "ask_owed_beside", owed)
    monkeypatch.setattr(dataset_main, "ask_waiting_beside", waiting, raising=False)
    monkeypatch.setattr(dataset_main, "ask_marked_beside", marked, raising=False)
    serving: list[bool] = []
    stop = dataset_main.asyncio.Event()
    stop.wait.side_effect = lambda: serving.append(score_drain.can_drain())

    await dataset_main.run()

    assert serving == [True]
    assert not score_drain.can_drain()
    # Its one start pass, for an owner whose rebuild start a dead process lost.
    owed.assert_called_once_with("sessions")
    # And its one drain ask, for a change whose drain start a dead process lost.
    waiting.assert_called_once_with("sessions")
    # And its one registry ask, for a mark whose ask a dead process lost.
    marked.assert_called_once_with("sessions")


async def test_catalog_worker_ends_its_start_pass_before_disposing_the_engine(
    monkeypatch,
):
    """A start pass still reading when the worker stops ends before the engine is
    disposed, so it never reads a disposed engine or outlives the worker's loop."""
    settings = SimpleNamespace(
        temporal=TemporalSettings(),
        job_temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(),
    )
    install_worker(monkeypatch, dataset_main, settings)
    monkeypatch.setattr(
        dataset_main, "DatasetActivities", lambda: SimpleNamespace(all=list)
    )
    monkeypatch.setattr(
        dataset_main, "ImageActivities", lambda: SimpleNamespace(all=list)
    )
    loop = asyncio.get_running_loop()
    running_at_dispose: list[list[asyncio.Task[object]]] = []

    async def owed_forever() -> None:
        """A start pass whose read never returns."""
        await asyncio.Event().wait()

    async def dispose_engine() -> None:
        """Record this loop's background starts still running."""
        running_at_dispose.append(
            [task for task in background._running if task.get_loop() is loop]
        )

    monkeypatch.setattr(
        dataset_main,
        "ask_owed_beside",
        lambda _sessions: background.run_beside(owed_forever, "start pass"),
    )
    monkeypatch.setattr(dataset_main, "dispose_engine", dispose_engine)

    await dataset_main.run()

    assert running_at_dispose == [[]]


@pytest.mark.parametrize(
    "key_setting", ["signing_key_file", "admission_signing_key_file"]
)
async def test_catalog_worker_refuses_private_key_before_connection(
    monkeypatch, tmp_path, key_setting
):
    """Neither publication nor evaluator admission private keys may enter catalog."""
    settings = signing_settings(tmp_path, monkeypatch)
    private = settings.runner_publication.signing_key_file
    settings.runner_publication.signing_key_file = None
    setattr(settings.runner_publication, key_setting, private)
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
    admission_public = tmp_path / "admission-public.pem"
    admission_public.write_bytes(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    settings = SimpleNamespace(
        deployment="prod",
        temporal=TemporalSettings(),
        runner_publication=RunnerPublicationSettings(
            public_key_file=public,
            signing_key_file=private,
            admission_public_key_file=admission_public,
            cloud_build=RunnerCloudBuildSettings(
                project="runner-project",
                location="us-east1",
                source_bucket="runner-source",
                toolchain_image="registry.test/toolchain@sha256:" + "1" * 64,
                service_account="build@runner-project.iam.gserviceaccount.com",
            ),
        ),
    )
    monkeypatch.setattr("ge_core.runner_publications.get_settings", lambda: settings)
    monkeypatch.setattr("ge_core.runner_build_admission.get_settings", lambda: settings)
    return settings


async def test_runner_worker_registers_only_trusted_build_execution(
    monkeypatch, tmp_path
):
    """The signing worker never registers catalog scripts or receipt storage."""
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    _, worker = install_worker(monkeypatch, runner_main, settings)
    state_directory = tmp_path / "state"
    monkeypatch.setenv("STATE_DIRECTORY", str(state_directory))
    monkeypatch.setattr(
        "ge_orchestrator.runner_build_executor.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )
    await runner_main.run()
    runner_main.build_events.consume.assert_called_once_with(
        settings.runner_publication.cloud_build, state_directory, "prod"
    )
    runner_main.build_events.consume.return_value.__aenter__.assert_awaited_once()
    registered = worker.call_args.kwargs
    assert registered["task_queue"] == settings.temporal.runner_image_task_queue
    assert registered["workflows"] == [RunnerImageWorkflow]
    assert registered["activities"] == ["runner"]
    assert registered["workflow_runner"] is WORKFLOW_RUNNER


async def test_signer_announces_readiness_after_worker_start(monkeypatch, tmp_path):
    """Systemd readiness follows successful Temporal connection and worker startup."""
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        "ge_orchestrator.runner_build_executor.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )

    def ready():
        """Reject an announcement before the worker has entered its context."""
        connection.assert_awaited_once()
        worker.return_value.__aenter__.assert_awaited_once()

    notification = MagicMock(side_effect=ready)
    monkeypatch.setattr(runner_main, "notify_ready", notification, raising=False)
    await runner_main.run()
    notification.assert_called_once()


async def test_failed_connection_never_announces_readiness(monkeypatch, tmp_path):
    """A connection failure keeps systemd startup failed rather than active."""
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    connection, _ = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        "ge_orchestrator.runner_build_executor.get_settings", lambda: settings
    )
    connection.side_effect = RuntimeError("connection failed")
    notification = MagicMock()
    monkeypatch.setattr(runner_main, "notify_ready", notification, raising=False)
    with pytest.raises(RuntimeError, match="connection failed"):
        await runner_main.run()
    notification.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "missing_public",
        "missing_private",
        "bad_public",
        "bad_private",
        "wrong_key",
        "mode",
        "missing_admission_public",
        "bad_admission_public",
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
    elif failure == "mode":
        config.signing_key_file.chmod(0o644)
    elif failure == "missing_admission_public":
        config.admission_public_key_file = None
    else:
        config.admission_public_key_file.write_text("not a PEM")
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


async def test_signing_worker_refuses_missing_managed_executor(monkeypatch, tmp_path):
    """Signing never falls back to persistent SSH or local source execution."""
    from ge_core.runner_publications import RunnerPublicationConfigurationError
    from ge_orchestrator import runner_main

    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.cloud_build = None
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        "ge_orchestrator.runner_build_executor.get_settings", lambda: settings
    )
    with pytest.raises(
        RunnerPublicationConfigurationError, match="managed Cloud Build"
    ):
        await runner_main.run()
    connection.assert_not_awaited()
    worker.assert_not_called()


async def test_template_requires_operator_pinned_managed_toolchain(
    monkeypatch, tmp_path
):
    """The template supplies required settings; a pinned digest enables startup."""
    from pathlib import Path

    from dotenv import dotenv_values

    from ge_orchestrator import runner_main

    template = Path(__file__).resolve().parents[3] / "infra/runner-builder/env.example"
    values = dotenv_values(template)
    prefix = "GE_RUNNER_PUBLICATION__CLOUD_BUILD__"
    supplied = {
        key.removeprefix(prefix).lower(): value
        for key, value in values.items()
        if key.startswith(prefix)
    }
    assert supplied["toolchain_image"] == ""
    supplied["toolchain_image"] = "registry.test/toolchain@sha256:" + "1" * 64
    settings = signing_settings(tmp_path, monkeypatch)
    settings.runner_publication.cloud_build = RunnerCloudBuildSettings(**supplied)
    connection, worker = install_worker(monkeypatch, runner_main, settings)
    monkeypatch.setattr(
        "ge_orchestrator.runner_build_executor.get_settings", lambda: settings
    )
    monkeypatch.setattr(
        runner_main, "RunnerImageActivities", lambda: SimpleNamespace(prepare="runner")
    )
    await runner_main.run()
    connection.assert_awaited_once()
    assert worker.call_args.kwargs["activities"] == ["runner"]


def test_runner_main_does_not_import_the_api():
    """The signing worker loads neither the API's services nor litellm at startup."""
    heavy = "('ge_api.services', 'ge_api.schemas', 'ge_api.db', 'litellm')"
    probe = (
        "import sys, ge_orchestrator.runner_main; "
        f"print(sorted(m for m in sys.modules if m.startswith({heavy})))"
    )
    loaded = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert loaded == "[]"
