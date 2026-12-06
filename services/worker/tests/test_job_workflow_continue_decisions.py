"""JobWorkflow continues only after a completed wait or a server suggestion."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from ge_worker.workflows import job_workflow as subject
from ge_worker.workflows.payloads import JobInput, JobState, JobStep, Phase


class Continued(Exception):
    """Capture the non-returning continue-as-new request."""


def test_a_new_run_does_not_consult_the_wait_patch(monkeypatch) -> None:
    """A fresh run must not continue before it has finished its own wait."""
    patched = Mock(return_value=True)
    monkeypatch.setattr(subject.workflow, "patched", patched)

    assert subject.JobWorkflow()._continue_after_wait() is False
    patched.assert_not_called()


async def test_replayed_waits_get_fresh_patch_ids_and_preserve_admission(
    monkeypatch,
) -> None:
    """Old waits replay unchanged; the next wake continues with the last phase."""
    instance = subject.JobWorkflow()
    request = JobInput(
        job_id="job-42",
        retry_seconds=17,
        last_phase=Phase.PREPARE,
        heartbeat_seconds=41,
    )

    def not_suggested() -> bool:
        """Keep the server from suggesting continuation."""
        return False

    info = SimpleNamespace(
        first_execution_run_id="first-run", is_continue_as_new_suggested=not_suggested
    )
    events = []
    reads = 0

    async def activity(name, payload, **_kwargs):
        """Return two queued states and fail rather than spin on a missed continue."""
        nonlocal reads
        events.append((name, payload))
        if name == "job_bind":
            return True
        if name == "job_state":
            reads += 1
            if reads > 2:
                pytest.fail("the second wake did not continue the workflow")
            return JobState(phase=Phase.ADMIT)
        assert name == "job_mark_waiting"

    async def wake(predicate):
        """Deliver one wake only after the workflow has armed its condition."""
        assert predicate() is False
        instance.wake()
        assert predicate() is True
        events.append(("wake",))

    def patched(patch_id):
        """Replay the first wait as old history and apply the second patch."""
        events.append(("patch", patch_id))
        return patch_id == "continue-after-wait-v1/2"

    # Review note: STA-264 and Tests rule 9 exclude a slow live wake-chain test.
    # This case checks per-wait patch outcomes and continuation input instead.
    def continued(value):
        """Stop at Temporal's continuation boundary with the actual payload."""
        events.append(("continue", value))
        raise Continued

    def workflow_info():
        """Return this run's Temporal information."""
        return info

    def deprecate_patch(_patch):
        """Ignore patch deprecation at the Temporal boundary."""
        return None

    monkeypatch.setattr(subject.workflow, "info", workflow_info)
    monkeypatch.setattr(subject.workflow, "execute_activity", activity)
    monkeypatch.setattr(subject.workflow, "wait_condition", wake)
    monkeypatch.setattr(subject.workflow, "patched", patched)
    monkeypatch.setattr(subject.workflow, "deprecate_patch", deprecate_patch)
    monkeypatch.setattr(subject.workflow, "continue_as_new", continued)

    with pytest.raises(Continued):
        await instance.run(request)

    step = JobStep(job_id="job-42", run_id="first-run")
    assert events == [
        ("job_bind", step),
        ("job_state", step),
        ("job_mark_waiting", step),
        ("wake",),
        ("patch", "continue-after-wait-v1/1"),
        ("job_state", step),
        ("job_mark_waiting", step),
        ("wake",),
        ("patch", "continue-after-wait-v1/2"),
        (
            "continue",
            JobInput(
                job_id="job-42",
                retry_seconds=17,
                last_phase=Phase.ADMIT,
                heartbeat_seconds=41,
            ),
        ),
    ]


async def test_server_suggested_continue_preserves_the_existing_phase(
    monkeypatch,
) -> None:
    """A server suggestion continues immediately with the entire current input."""
    instance = subject.JobWorkflow()
    request = JobInput(
        job_id="job-73", retry_seconds=23, last_phase=Phase.POLL, heartbeat_seconds=37
    )

    def suggested() -> bool:
        """Ask the workflow to continue immediately."""
        return True

    info = SimpleNamespace(
        first_execution_run_id="first-run", is_continue_as_new_suggested=suggested
    )
    activities = []
    continuation = []
    patched = Mock(return_value=True)

    async def activity(name, payload, **_kwargs):
        """Only binding may happen before the suggested continuation."""
        activities.append((name, payload))
        assert name == "job_bind"
        return True

    def continued(value):
        """Capture the request without starting another Temporal run."""
        continuation.append(value)
        raise Continued

    def workflow_info():
        """Return this run's Temporal information."""
        return info

    def deprecate_patch(_patch):
        """Ignore patch deprecation at the Temporal boundary."""
        return None

    monkeypatch.setattr(subject.workflow, "info", workflow_info)
    monkeypatch.setattr(subject.workflow, "execute_activity", activity)
    monkeypatch.setattr(subject.workflow, "patched", patched)
    monkeypatch.setattr(subject.workflow, "deprecate_patch", deprecate_patch)
    monkeypatch.setattr(subject.workflow, "continue_as_new", continued)

    with pytest.raises(Continued):
        await instance.run(request)

    assert activities == [("job_bind", JobStep(job_id="job-73", run_id="first-run"))]
    assert continuation == [request]
    patched.assert_not_called()


async def test_recorded_history_replays_across_the_upgrade() -> None:
    """The saved history remains deterministic across the wait patch upgrade."""
    path = (
        Path(__file__).parent / "data" / "job_workflow_continue_after_wait_history.json"
    )
    history = WorkflowHistory.from_json("job-upgraded", path.read_text())

    # Review note: STA-264 and Tests rule 9 exclude a slow live-upgrade test.
    # This replay checks the saved upgrade history, not an active run.
    await Replayer(workflows=[subject.JobWorkflow]).replay_workflow(history)
