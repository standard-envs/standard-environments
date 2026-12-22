from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.service import RPCError, RPCStatusCode

from ge_api import temporal_client
from ge_api.services import temporal_control
from ge_api.services.dataset_pipelines import (
    PipelineWorkflowClosed,
    PipelineWorkflowMissing,
    PipelineWorkflowRefused,
)
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_core.ports.gateway_cleanup import CleanupVersion


def _definition() -> DatasetPipelineDefinition:
    return DatasetPipelineDefinition(
        catalog_dataset_id="example/ready",
        dataset_root=PurePosixPath("ready"),
        tasks_path=PurePosixPath("ready/tasks"),
        manifest_path=PurePosixPath("ready/tasks/dataset.toml"),
        task_index_path=PurePosixPath("ready/task-index.json"),
        source_id="example/source",
        source_revision="a" * 40,
        family="test-family",
        readiness="runnable",
        task_count=4,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "c" * 64,
        admission_path=PurePosixPath("ready/admission.json"),
        admission_digest="sha256:" + "d" * 64,
        admission_decision="pass",
    )


async def test_concurrent_first_use_shares_one_temporal_connection(
    monkeypatch,
) -> None:
    calls = 0
    release = asyncio.Event()

    class HealthyService:
        async def check_health(self, **kwargs):
            assert kwargs == {"timeout": timedelta(seconds=3)}
            return True

    class Connected:
        service_client = HealthyService()

    async def connect(*_args, **kwargs):
        nonlocal calls
        calls += 1
        assert kwargs["lazy"] is True
        await release.wait()
        return Connected()

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    first = asyncio.create_task(control._client())  # noqa: SLF001
    second = asyncio.create_task(control._client())  # noqa: SLF001
    await asyncio.sleep(0)
    release.set()
    first_client, second_client = await asyncio.gather(first, second)

    assert calls == 1
    assert first_client is second_client


async def test_first_use_refuses_a_non_temporal_listener(monkeypatch) -> None:
    class WrongService:
        async def check_health(self, **kwargs):
            assert kwargs == {"timeout": timedelta(seconds=3)}
            return False

    class AcceptedConnection:
        service_client = WrongService()

    async def connect(*_args, **kwargs):
        assert kwargs["lazy"] is True
        return AcceptedConnection()

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    try:
        await control._client()  # noqa: SLF001
    except ConnectionError as error:
        assert str(error) == "Temporal at localhost:7233 failed its health check"
    else:
        raise AssertionError("a non-Temporal listener passed the health check")


async def test_concurrent_failed_health_check_is_shared_and_retryable(
    monkeypatch,
) -> None:
    health_checks = 0
    health_started = asyncio.Event()
    release_health = asyncio.Event()

    class UnhealthyService:
        async def check_health(self, **kwargs):
            nonlocal health_checks
            health_checks += 1
            assert kwargs == {"timeout": timedelta(seconds=3)}
            health_started.set()
            await release_health.wait()
            return False

    class AcceptedConnection:
        service_client = UnhealthyService()

    async def connect(*_args, **kwargs):
        assert kwargs["lazy"] is True
        return AcceptedConnection()

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    callers = [
        asyncio.create_task(control._client()),  # noqa: SLF001
        asyncio.create_task(control._client()),  # noqa: SLF001
    ]
    await asyncio.wait_for(health_started.wait(), timeout=1)
    release_health.set()
    errors = await asyncio.gather(*callers, return_exceptions=True)

    assert health_checks == 1
    assert all(isinstance(error, ConnectionError) for error in errors)

    with pytest.raises(ConnectionError):
        await control._client()  # noqa: SLF001
    assert health_checks == 2


async def test_start_serializes_the_exact_host_path_free_definition() -> None:
    class RecordingClient:
        calls: list[tuple[str, dict[str, object], dict[str, object]]] = []

        async def start_workflow(
            self, workflow: str, request: dict[str, object], **options: object
        ) -> None:
            self.calls.append((workflow, request, options))

    run_id = uuid4()
    definition_id = uuid4()
    definition = _definition()
    client = RecordingClient()
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(dataset_task_queue="dataset-tests"),
        client=client,  # type: ignore[arg-type]
    )

    workflow_id = await control.start(
        run_id=run_id,
        definition_id=definition_id,
        definition=definition,
    )

    assert workflow_id == f"dataset-publish-{run_id}"
    assert client.calls == [
        (
            "DatasetPublishWorkflow",
            {
                "run_id": str(run_id),
                "definition_id": str(definition_id),
                "definition": definition.model_dump(mode="json"),
                "auto_publish_images": False,
                "taxonomy_task_budget": definition.task_count,
            },
            {
                "id": workflow_id,
                "task_queue": "dataset-tests",
                "id_reuse_policy": WorkflowIDReusePolicy.REJECT_DUPLICATE,
                "id_conflict_policy": WorkflowIDConflictPolicy.USE_EXISTING,
            },
        )
    ]
    retained = {"manifest_digest": "sha256:" + "f" * 64, "attempt": 1, "task_total": 4}
    await control.start(
        run_id=uuid4(),
        definition_id=definition_id,
        definition=definition,
        resume=retained,
    )
    assert client.calls[1][1]["resume"] == retained
    assert client.calls[0][1]["definition"] == {
        "catalog_dataset_id": "example/ready",
        "dataset_root": "ready",
        "tasks_path": "ready/tasks",
        "manifest_path": "ready/tasks/dataset.toml",
        "task_index_path": "ready/task-index.json",
        "source_id": "example/source",
        "source_revision": "a" * 40,
        "family": "test-family",
        "readiness": "runnable",
        "task_count": 4,
        "adapter_name": "catalog-adoption",
        "adapter_version": "1",
        "mapping_digest": "sha256:" + "c" * 64,
        "admission_path": "ready/admission.json",
        "admission_digest": "sha256:" + "d" * 64,
        "admission_decision": "pass",
    }


async def test_start_opts_into_auto_image_publish_when_the_setting_is_on() -> None:
    """The default-off switch flips on through the platform setting (ticket 175)."""

    class RecordingClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def start_workflow(
            self, workflow: str, request: dict[str, object], **options: object
        ) -> None:
            self.calls.append(request)

    client = RecordingClient()
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(dataset_auto_publish_images=True),
        client=client,  # type: ignore[arg-type]
    )

    await control.start(run_id=uuid4(), definition_id=uuid4(), definition=_definition())

    assert client.calls[0]["auto_publish_images"] is True


@pytest.mark.parametrize(
    ("code", "non_retryable", "waits"),
    [
        ("build_host_unreachable", False, True),
        # PR 453 Codex: `_run_argv` raises these; `CONNECTIVITY_ERRORS` names them.
        ("command_timeout", False, True),
        ("command_start_failed", False, True),
        ("image_wrong_arch", True, False),
        # Not in the orchestrator's `_NON_RETRYABLE`, and still permanent.
        ("portfolio_invalid", False, False),
    ],
)
async def test_a_failed_publish_reports_the_classified_cause_and_whether_to_wait(
    monkeypatch, code, non_retryable, waits
) -> None:
    """458. The shape is the real history of `dataset-images/plain/or-clarify`, run
    01a0c1f5: ActivityError > the classified error > a synthetic `ImagePublishError`."""
    from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
    from temporalio.exceptions import ActivityError, ApplicationError, RetryState

    from ge_api.services.temporal_control import TemporalDatasetWorkflowClient

    detail = "ssh beast: connect to host port 22: Operation timed out"
    # `raise _application_error(exc) from exc`: the converter nests the Python cause.
    synthetic = ApplicationError(f"{code}: {detail}", type="ImagePublishError")
    classified = ApplicationError(detail, type=code, non_retryable=non_retryable)
    classified.__cause__ = synthetic
    wrapped = ActivityError(
        "Activity task failed",
        scheduled_event_id=5,
        started_event_id=6,
        identity="worker",
        activity_type="dataset_images_inventory",
        activity_id="1",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    wrapped.__cause__ = classified

    closed = datetime(2026, 10, 30, 12, tzinfo=UTC)

    class Handle:
        async def describe(self):
            return SimpleNamespace(
                status=WorkflowExecutionStatus.FAILED, close_time=closed
            )

        async def result(self):
            raise WorkflowFailureError(cause=wrapped)

    control = TemporalDatasetWorkflowClient.__new__(TemporalDatasetWorkflowClient)

    async def client():
        return SimpleNamespace(get_workflow_handle=lambda *_a, **_k: Handle())

    monkeypatch.setattr(control, "_client", client)
    status = await control.poll_images("dataset-images/plain/example")

    assert (status.done, status.failed) == (True, True)
    assert status.error == f"{code}: {detail}"
    assert status.retryable is waits
    assert status.closed_at == closed


async def test_a_finished_publish_reports_when_it_started(monkeypatch) -> None:
    """A run inventories first, so the worker reads its start, not only its close."""
    from temporalio.client import WorkflowExecutionStatus

    from ge_api.services.temporal_control import TemporalDatasetWorkflowClient

    began = datetime(2026, 10, 30, 12, tzinfo=UTC)

    class Handle:
        """A finished run's handle."""

        async def describe(self):
            """Report the run as completed, with its start and close times."""
            return SimpleNamespace(
                status=WorkflowExecutionStatus.COMPLETED,
                start_time=began,
                close_time=began + timedelta(minutes=14),
            )

        async def result(self):
            """Return the run's result, which is empty here."""
            return None

    control = TemporalDatasetWorkflowClient.__new__(TemporalDatasetWorkflowClient)

    async def client():
        """Return a client whose handle is that run."""
        return SimpleNamespace(get_workflow_handle=lambda *_a, **_k: Handle())

    monkeypatch.setattr(control, "_client", client)
    status = await control.poll_images("dataset-images/plain/example")

    assert (status.done, status.failed, status.started_at) == (True, False, began)


async def test_a_client_presents_its_certificate_when_tls_is_configured(
    monkeypatch, tmp_path
) -> None:
    """The hosted frontend refuses a connection without a client certificate."""
    for name, body in (("ca.pem", b"ca"), ("worker.pem", b"cert"), ("key.pem", b"key")):
        (tmp_path / name).write_bytes(body)
    seen: dict[str, object] = {}

    async def connect(endpoint, **kwargs):
        seen.update(kwargs, endpoint=endpoint)
        return SimpleNamespace()

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    settings = TemporalSettings(
        endpoint="ge-temporal:7233",
        namespace="ge-dev",
        tls_ca_file=tmp_path / "ca.pem",
        tls_cert_file=tmp_path / "worker.pem",
        tls_key_file=tmp_path / "key.pem",
        tls_server_name="ge-temporal",
    )

    await temporal_client.connect_temporal(settings)

    tls = seen["tls"]
    assert seen["endpoint"] == "ge-temporal:7233" and seen["namespace"] == "ge-dev"
    assert tls.server_root_ca_cert == b"ca" and tls.domain == "ge-temporal"
    assert tls.client_cert == b"cert" and tls.client_private_key == b"key"


async def test_a_client_without_tls_settings_connects_in_plaintext(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def connect(endpoint, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    await temporal_client.connect_temporal(TemporalSettings(), lazy=True)
    assert seen["tls"] is False and seen["lazy"] is True


def test_tls_settings_need_the_certificate_and_key_together(tmp_path) -> None:
    with pytest.raises(ValueError, match="together"):
        TemporalSettings(tls_cert_file=tmp_path / "worker.pem")


async def test_an_unreachable_temporal_is_a_dispatch_failure_and_a_fail_open_probe(
    monkeypatch,
) -> None:
    """Client.connect raises RuntimeError (\"Failed client connect\") when the
    frontend is down: sync answers 503 and the submit-time probe fails open."""
    from ge_api.services.dataset_images import ImagePublishError
    from ge_api.services.dataset_pipelines import PipelineWorkflowDispatchFailed

    async def connect(*_args, **_kwargs):
        raise RuntimeError("Failed client connect: Server connection error")

    monkeypatch.setattr(temporal_client.Client, "connect", connect)
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await control.sync_catalog()
    with pytest.raises(ImagePublishError):
        await control.probe_liveness({"r/ds-env@sha256:" + "e" * 64})


async def test_an_unreadable_client_certificate_is_a_dispatch_failure_and_fail_open(
    tmp_path,
) -> None:
    """PR 525 review: connect_temporal reads the TLS files, so a missing one
    must not surface as a 500 from sync or break a submit."""
    from ge_api.services.dataset_images import ImagePublishError
    from ge_api.services.dataset_pipelines import PipelineWorkflowDispatchFailed

    missing = tmp_path / "gone"
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(
            tls_ca_file=missing / "ca.pem",
            tls_cert_file=missing / "client.pem",
            tls_key_file=missing / "client-key.pem",
        )
    )

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await control.sync_catalog()
    with pytest.raises(ImagePublishError):
        await control.probe_liveness({"r/ds-env@sha256:" + "e" * 64})


async def test_a_repository_import_starts_once_on_the_import_queue() -> None:
    """`RepoImportWorkflow` by name, one id per import; a repeat joins the first."""
    from temporalio.exceptions import WorkflowAlreadyStartedError

    calls: list[tuple[tuple, dict]] = []

    class Recording:
        """A Temporal client that records starts and refuses a repeated id."""

        async def start_workflow(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            """Record the start; a known id raises as Temporal does."""
            if any(kwargs["id"] == seen["id"] for _, seen in calls):
                raise WorkflowAlreadyStartedError(kwargs["id"], args[0])
            calls.append((args, kwargs))

    settings = TemporalSettings(import_task_queue="ge-repo-imports.test")
    control = TemporalDatasetWorkflowClient(settings, client=Recording())  # type: ignore[arg-type]
    import_id = uuid4()
    await control.start_repo_import(import_id)
    await control.start_repo_import(import_id)
    assert calls == [
        (
            ("RepoImportWorkflow", str(import_id)),
            {"id": f"repo-import-{import_id}", "task_queue": "ge-repo-imports.test"},
        )
    ]


async def test_a_repository_snapshot_start_signals_a_running_refresh() -> None:
    """A second event joins the run and asks it to read the branch again."""
    calls: list[tuple[tuple, dict]] = []

    class Recording:
        """A Temporal client that records starts."""

        async def start_workflow(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            """Record the start."""
            calls.append((args, kwargs))

    settings = TemporalSettings(import_task_queue="ge-repo-imports.test")
    control = TemporalDatasetWorkflowClient(settings, client=Recording())  # type: ignore[arg-type]
    source_id = uuid4()
    await control.start_repo_snapshot(source_id)
    assert calls == [
        (
            ("RepoSnapshotWorkflow", str(source_id)),
            {
                "id": f"repo-snapshot-{source_id}",
                "task_queue": "ge-repo-imports.test",
                "id_conflict_policy": WorkflowIDConflictPolicy.USE_EXISTING,
                "start_signal": "ask",
            },
        )
    ]


async def test_the_catalog_search_build_is_one_workflow_per_deployment() -> None:
    """A stack sharing the namespace must never join this deployment's build."""
    calls: list[dict] = []

    class Recording:
        """A Temporal client that records starts."""

        async def start_workflow(self, *_args, **kwargs):  # type: ignore[no-untyped-def]
            """Record the start."""
            calls.append(kwargs)

    settings = TemporalSettings().for_deployment("prod")
    control = TemporalDatasetWorkflowClient(settings, client=Recording())  # type: ignore[arg-type]
    await control.start_catalog_search_build()
    assert calls[0]["id"] == "catalog-search-index.prod"
    assert calls[0]["task_queue"] == settings.control_task_queue


# Review finding (round 3, routing does not isolate marks) shown invalid: marks carry no
# deployment by design, any deployment's pass registers them under the dataset's
# advisory lock, and main's row read every mark on every deployment too.
async def test_the_round_registry_is_one_workflow_per_deployment() -> None:
    """Each deployment asks its own registry workflow, on its own control queue."""
    calls: list[dict] = []

    class Recording:
        """A Temporal client that records starts."""

        async def start_workflow(self, *_args, **kwargs):  # type: ignore[no-untyped-def]
            """Record the start."""
            calls.append(kwargs)

    for deployment in ("prod", "mine"):
        settings = TemporalSettings().for_deployment(deployment)
        control = TemporalDatasetWorkflowClient(settings, client=Recording())  # type: ignore[arg-type]
        await control.start_round_registry()
    assert [(c["id"], c["task_queue"], c["start_signal"]) for c in calls] == [
        ("round-registry.prod", "ge-runs-control.prod", "ask"),
        ("round-registry.mine", "ge-runs-control.mine", "ask"),
    ]


async def test_a_cleanup_ask_sends_its_secrets_before_the_ask() -> None:
    """`discard` only stores, so the pass that `ask` starts must find them stored."""
    calls: list[tuple[str, object]] = []

    class Recording:
        """A Temporal client that records starts."""

        async def start_workflow(self, *_args, **kwargs):  # type: ignore[no-untyped-def]
            """Record the start's signal."""
            calls.append((kwargs["start_signal"], [*kwargs["start_signal_args"]]))

    control = TemporalDatasetWorkflowClient(TemporalSettings(), client=Recording())  # type: ignore[arg-type]
    discarded = CleanupVersion("secret", "file:0a")
    await control.start_gateway_cleanup([discarded])
    await control.start_gateway_cleanup()
    assert calls == [("discard", [[discarded]]), ("ask", []), ("ask", [])]


class _RefusingStartClient:
    """A Temporal client whose every start raises the given error."""

    def __init__(self, error: Exception) -> None:
        """Hold the error each start raises."""
        self.error = error

    async def start_workflow(self, *args: object, **kwargs: object) -> None:
        """Raise the configured error."""
        del args, kwargs
        raise self.error


@pytest.mark.parametrize(
    "status",
    [
        RPCStatusCode.INVALID_ARGUMENT,
        RPCStatusCode.NOT_FOUND,
        RPCStatusCode.PERMISSION_DENIED,
    ],
)
async def test_a_start_temporal_refuses_for_good_is_a_refusal(status) -> None:
    """A start Temporal refused on its content, namespace or permission is a refusal."""
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=_RefusingStartClient(RPCError("refused", status, b"")),  # type: ignore[arg-type]
    )

    with pytest.raises(PipelineWorkflowRefused):
        await control.start(
            run_id=uuid4(), definition_id=uuid4(), definition=_definition()
        )


async def test_a_start_after_the_execution_closed_says_it_closed() -> None:
    """Under REJECT_DUPLICATE a closed execution's id refuses a start: that is the run's
    one execution having run, reported as closed rather than as a refusal."""
    from temporalio.exceptions import WorkflowAlreadyStartedError

    error = WorkflowAlreadyStartedError("dataset-publish-x", "DatasetPublishWorkflow")
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=_RefusingStartClient(error),  # type: ignore[arg-type]
    )

    with pytest.raises(PipelineWorkflowClosed):
        await control.start(
            run_id=uuid4(), definition_id=uuid4(), definition=_definition()
        )


async def test_an_unanswered_start_is_not_a_refusal() -> None:
    """A start whose reply may be lost raises as itself, so the caller asks again."""
    error = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=_RefusingStartClient(error),  # type: ignore[arg-type]
    )

    with pytest.raises(RPCError) as caught:
        await control.start(
            run_id=uuid4(), definition_id=uuid4(), definition=_definition()
        )
    assert not isinstance(caught.value, PipelineWorkflowRefused)


class _CancelHandle:
    """A workflow handle whose cancel raises the configured error, or succeeds."""

    def __init__(self, error: Exception | None) -> None:
        """Hold the error the cancel raises, if any."""
        self.error = error

    async def cancel(self) -> None:
        """Raise the configured error, or accept the cancel."""
        if self.error is not None:
            raise self.error


class _CancelClient:
    """A Temporal client whose every workflow handle is the given one."""

    def __init__(self, handle: _CancelHandle) -> None:
        """Hold the handle every lookup returns, and record the ids looked up."""
        self.handle = handle
        self.looked_up: list[str] = []

    def get_workflow_handle(self, workflow_id: str, **kwargs: object) -> _CancelHandle:
        """Record the workflow id asked for, and return the handle."""
        del kwargs
        self.looked_up.append(workflow_id)
        return self.handle


async def test_a_not_found_cancel_means_no_execution() -> None:
    """A NOT_FOUND cancel answer means Temporal holds no execution under the id."""
    error = RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    client = _CancelClient(_CancelHandle(error))
    control = TemporalDatasetWorkflowClient(TemporalSettings(), client=client)  # type: ignore[arg-type]

    with pytest.raises(PipelineWorkflowMissing):
        await control.cancel(workflow_id="dataset-publish-x")
    assert client.looked_up == ["dataset-publish-x"]


async def test_another_cancel_error_is_not_a_missing_execution() -> None:
    """Any other RPC error raises as itself: an outage never reads as no execution."""
    error = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=_CancelClient(_CancelHandle(error)),  # type: ignore[arg-type]
    )

    with pytest.raises(RPCError) as caught:
        await control.cancel(workflow_id="dataset-publish-x")
    assert not isinstance(caught.value, PipelineWorkflowMissing)


async def test_waking_a_deleted_row_signals_its_workflow_and_ignores_not_found() -> (
    None
):
    """A committed row delete needs no retry when its workflow already closed."""
    from temporalio.service import RPCError, RPCStatusCode

    calls: list[tuple[str, str]] = []

    class Handle:
        """A Temporal handle whose run closed before the row-delete wake."""

        async def signal(self, name: str) -> None:
            """Record the signal, then answer as Temporal does for no open run."""
            calls.append((workflow_id, name))
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")

    class Recording:
        """The one client whose lookup records the exact workflow id."""

        def get_workflow_handle(self, selected_id: str) -> Handle:
            """Return the fake handle for the requested workflow."""
            assert selected_id == workflow_id
            return Handle()

    workflow_id = "plugin-run/9a7a9f26-e2ec-4db8-90e0-f1e5d1c33ee0"
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=Recording(),  # type: ignore[arg-type]
    )

    await control.wake_workflow(workflow_id=workflow_id)

    assert calls == [(workflow_id, "wake")]


async def test_wake_retries_a_temporal_unavailable_failure_with_backoff(
    monkeypatch,
) -> None:
    """A transient signal error waits before retrying the exact wake."""
    from temporalio.service import RPCError, RPCStatusCode

    calls = 0
    waits: list[float] = []

    class Handle:
        """Fail the first signal with a transient service error."""

        async def signal(self, name: str) -> None:
            """Count each `wake`; only the first fails."""
            nonlocal calls
            assert name == "wake"
            calls += 1
            if calls == 1:
                raise RPCError(
                    "temporarily unavailable", RPCStatusCode.UNAVAILABLE, b""
                )

    class Recording:
        """Return the fake handle for the selected workflow."""

        def get_workflow_handle(self, selected_id: str) -> Handle:
            """The failing handle, for the expected workflow only."""
            assert selected_id == workflow_id
            return Handle()

    async def sleep(seconds: float) -> None:
        """Record failure backoff without delaying the test."""
        waits.append(seconds)

    monkeypatch.setattr(temporal_control.asyncio, "sleep", sleep)
    workflow_id = "plugin-run/9a7a9f26-e2ec-4db8-90e0-f1e5d1c33ee0"
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=Recording(),  # type: ignore[arg-type]
    )

    await control.wake_workflow(workflow_id=workflow_id)

    assert calls == 2
    assert waits == [1.0]


async def test_persistent_temporal_unavailable_wake_yields_to_reconcile(
    monkeypatch, caplog
) -> None:
    """A persistent transient failure yields to the shared reconcile."""
    from temporalio.service import RPCError, RPCStatusCode

    calls: list[tuple[str, str]] = []

    class Handle:
        """Fail each signal as during a sustained Temporal outage."""

        async def signal(self, name: str) -> None:
            """Record the signal and answer with an unavailable status."""
            calls.append((workflow_id, name))
            raise RPCError("temporarily unavailable", RPCStatusCode.UNAVAILABLE, b"")

    class Recording:
        """Return the failure handle for the exact workflow requested."""

        def get_workflow_handle(self, selected_id: str) -> Handle:
            """Record no other workflow than the deleted row's workflow."""
            assert selected_id == workflow_id
            return Handle()

    workflow_id = "plugin-run/9a7a9f26-e2ec-4db8-90e0-f1e5d1c33ee0"
    monkeypatch.setattr(
        temporal_control, "WAKE_WORKFLOW_DEADLINE_SECONDS", 0.01, raising=False
    )
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=Recording(),  # type: ignore[arg-type]
    )

    await asyncio.wait_for(control.wake_workflow(workflow_id=workflow_id), timeout=0.5)

    assert calls == [(workflow_id, "wake")]
    assert workflow_id in caplog.text and "reconcile" in caplog.text


@pytest.mark.parametrize("error_type", [ConnectionError, OSError, RuntimeError])
async def test_wake_workflow_transport_setup_errors_yield_to_reconcile(
    monkeypatch, caplog, error_type
) -> None:
    """A failed client connection or TLS read leaves the committed row for reconcile."""
    workflow_id = "plugin-run/9a7a9f26-e2ec-4db8-90e0-f1e5d1c33ee0"
    control = TemporalDatasetWorkflowClient(TemporalSettings())

    async def fail_client():
        """Fail before Temporal can return a workflow handle."""
        raise error_type("client setup failed")

    monkeypatch.setattr(control, "_client", fail_client)

    await control.wake_workflow(workflow_id=workflow_id)

    assert workflow_id in caplog.text and "reconcile" in caplog.text


async def test_nonretryable_temporal_wake_yields_to_reconcile(caplog) -> None:
    """A failed post-commit wake does not turn a completed delete into an error."""
    from temporalio.service import RPCError, RPCStatusCode

    calls: list[tuple[str, str]] = []

    class Handle:
        """Fail the signal with a terminal Temporal status."""

        async def signal(self, name: str) -> None:
            """Record the workflow wake and reject it as unauthorized."""
            calls.append((workflow_id, name))
            raise RPCError("permission denied", RPCStatusCode.PERMISSION_DENIED, b"")

    class Recording:
        """Return the failure handle for the requested workflow."""

        def get_workflow_handle(self, selected_id: str) -> Handle:
            """Return no handle for any workflow other than the deleted row."""
            assert selected_id == workflow_id
            return Handle()

    workflow_id = "plugin-run/9a7a9f26-e2ec-4db8-90e0-f1e5d1c33ee0"
    control = TemporalDatasetWorkflowClient(
        TemporalSettings(),
        client=Recording(),  # type: ignore[arg-type]
    )

    await control.wake_workflow(workflow_id=workflow_id)

    assert calls == [(workflow_id, "wake")]
    assert workflow_id in caplog.text and "reconcile" in caplog.text
