"""TaskQaWorkflow's credential expiry deadline: arming, refreshable sign-ins, replay."""

import pytest
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store


async def test_a_run_waiting_before_the_expiry_deadline_patch_replays(
    monkeypatch,
) -> None:
    """A pre-patch history whose poll carried `expires_at` fails without `patched` and
    replays with no timer under `TaskQaWorkflow`."""
    from pathlib import Path

    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
    from temporalio.workflow import NondeterminismError

    from ge_worker.workflows import task_qa

    recorded = (
        Path(__file__).parent / "data" / "task_qa_before_expiry_deadline_history.json"
    )
    history = WorkflowHistory.from_json("task-qa", recorded.read_text())
    await Replayer(workflows=[task_qa.TaskQaWorkflow]).replay_workflow(history)
    real_patched = task_qa.workflow.patched
    monkeypatch.setattr(
        task_qa.workflow,
        "patched",
        lambda pid: (
            True if pid.startswith(task_qa.CREDENTIAL_EXPIRY) else real_patched(pid)
        ),
    )
    with pytest.raises(NondeterminismError):
        await Replayer(
            workflows=[task_qa.TaskQaWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(history)
