"""#1075: a new workflow run reuses the libraries its workflow imports."""

import sys
import time

import pytest
from temporalio import workflow
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_api.temporal_client import WORKFLOW_RUNNER
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingWorkflow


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


async def test_a_new_run_costs_a_fraction_of_reimporting_its_libraries() -> None:
    """Preparing a run (what each new run does on the event loop) skips ge_core."""
    definition = workflow._Definition.must_from_class(HousekeepingWorkflow)

    def cost(runner: SandboxedWorkflowRunner) -> float:
        """The fastest of five preparations, after one to warm the process."""
        runner.prepare_workflow(definition)
        times = []
        for _ in range(5):
            start = time.perf_counter()
            runner.prepare_workflow(definition)
            times.append(time.perf_counter() - start)
        return min(times)

    assert cost(WORKFLOW_RUNNER) < cost(SandboxedWorkflowRunner()) / 3


async def test_a_run_reuses_the_settings_libraries_the_process_imported(
    monkeypatch,
) -> None:
    """A new run holds no other copy of pydantic_settings, dotenv or ge_worker.settings
    than the process's; a name not yet imported is absent, as passthrough is lazy."""
    instances: list = []
    create_instance = SandboxedWorkflowRunner.create_instance

    def keep(self, details):
        """Build the instance as usual and keep it for inspection."""
        instance = create_instance(self, details)
        instances.append(instance)
        return instance

    monkeypatch.setattr(SandboxedWorkflowRunner, "create_instance", keep)
    definition = workflow._Definition.must_from_class(HousekeepingWorkflow)

    WORKFLOW_RUNNER.prepare_workflow(definition)

    sandbox_modules = instances[0].importer.new_modules
    for name in ("pydantic_settings", "dotenv", "ge_worker.settings"):
        assert sandbox_modules.get(name, sys.modules[name]) is sys.modules[name]
