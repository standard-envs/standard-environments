"""#1075: a new workflow run reuses the libraries its workflow imports."""

import sys
from types import ModuleType

import pytest
from temporalio import workflow
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_api.temporal_client import WORKFLOW_RUNNER
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingWorkflow

_PASSTHROUGH_PACKAGES = (
    "ge_core",
    "ge_worker.settings",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "dotenv",
    "annotated_types",
    "typing_inspection",
    "typing_extensions",
)


def _prepare_sandbox_modules(
    monkeypatch: pytest.MonkeyPatch, runner: SandboxedWorkflowRunner
) -> dict[str, ModuleType]:
    """Prepare one `HousekeepingWorkflow` run and return its sandbox module map."""
    instances: list = []
    create_instance = SandboxedWorkflowRunner.create_instance

    def keep(self, details):
        """Build the instance as usual and keep it for inspection."""
        instance = create_instance(self, details)
        instances.append(instance)
        return instance

    monkeypatch.setattr(SandboxedWorkflowRunner, "create_instance", keep)
    definition = workflow._Definition.must_from_class(HousekeepingWorkflow)

    runner.prepare_workflow(definition)

    # Temporal's internal sandbox module map, pinned by our temporalio version.
    return instances[0].importer.new_modules


@pytest.mark.parametrize("scope", ["control", "imports", "host"])
def test_every_worker_runs_its_workflows_in_the_shared_sandbox(
    monkeypatch, scope: str
) -> None:
    """Each queue's Worker gets the runner that passes the libraries through."""
    built: list[dict] = []

    def worker(client, **kwargs):
        """Record the Worker's arguments instead of connecting to Temporal."""
        built.append(kwargs)

    monkeypatch.setattr(worker_main, "Worker", worker)
    activities = JobActivities(object(), object(), TemporalSettings(), host_queue="q")  # type: ignore[arg-type]

    worker_main._worker(object(), scope, "q", activities, WorkerSettings())  # type: ignore[arg-type]

    assert built[0]["workflow_runner"] is WORKFLOW_RUNNER
    names = {
        workflow._Definition.must_from_class(cls).name for cls in built[0]["workflows"]
    }
    assert ("SearchV2IndexWorkflow" in names) == (scope == "control")


def test_the_finish_worker_runs_only_the_steps_that_walk_a_run_tree(
    monkeypatch,
) -> None:
    """No workflow shares its process, so a large tree stalls no workflow task."""
    built: list[dict] = []
    monkeypatch.setattr(
        worker_main, "Worker", lambda client, **kwargs: built.append(kwargs)
    )
    activities = JobActivities(object(), object(), TemporalSettings(), host_queue=None)  # type: ignore[arg-type]

    worker_main._worker(object(), "finish", "q", activities, WorkerSettings())  # type: ignore[arg-type]

    assert "workflows" not in built[0]
    assert {worker_main.activity_name(fn) for fn in built[0]["activities"]} == {
        "job_terminalize"
    }


def test_the_score_worker_runs_its_workflow_in_the_shared_sandbox(monkeypatch) -> None:
    """The score queue's Worker gets the same runner as every other queue's."""
    built: list[dict] = []
    monkeypatch.setattr(
        worker_main, "Worker", lambda client, **kwargs: built.append(kwargs)
    )

    worker_main._score_worker(object(), "q", WorkerSettings(), object())  # type: ignore[arg-type]

    assert built[0]["workflow_runner"] is WORKFLOW_RUNNER


async def test_a_new_run_reuses_passed_through_libraries_instead_of_reimporting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preparing a run reuses `ge_core` and libraries while isolating workflow code."""
    sandbox_modules = _prepare_sandbox_modules(monkeypatch, WORKFLOW_RUNNER)
    reimported = {
        name
        for name, mod in sandbox_modules.items()
        if mod is not sys.modules.get(name)
    }
    reused = {
        name for name, mod in sandbox_modules.items() if mod is sys.modules.get(name)
    }

    reimported_libs = [
        name
        for name in sorted(reimported)
        if any(
            name == pkg or name.startswith(f"{pkg}.") for pkg in _PASSTHROUGH_PACKAGES
        )
    ]
    assert "ge_worker.workflows.housekeeping" in reimported
    assert reimported_libs == []
    assert any(name == "ge_core" or name.startswith("ge_core.") for name in reused)


async def test_a_run_reuses_the_settings_libraries_the_process_imported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new run holds no other copy of pydantic_settings, dotenv or ge_worker.settings
    than the process's; a name not yet imported is absent, as passthrough is lazy."""
    sandbox_modules = _prepare_sandbox_modules(monkeypatch, WORKFLOW_RUNNER)
    for name in ("pydantic_settings", "dotenv", "ge_worker.settings"):
        assert sandbox_modules.get(name, sys.modules[name]) is sys.modules[name]
