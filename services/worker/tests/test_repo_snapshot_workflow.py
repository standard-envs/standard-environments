"""`RepoSnapshotWorkflow` reads again when an event arrives during a refresh."""

from __future__ import annotations

import pytest
from temporalio.exceptions import ActivityError

from ge_worker.workflows import repo_snapshot
from ge_worker.workflows.repo_snapshot import RepoSnapshotWorkflow


async def test_an_event_during_a_refresh_runs_one_more_pass(monkeypatch) -> None:
    """A second push signals the running refresh; it must not be coalesced away."""
    calls: list[int] = []
    refresh = RepoSnapshotWorkflow()

    async def record(*_args, **_kwargs):
        """Record the pass; the first one gets the second event's ask."""
        calls.append(1)
        if len(calls) == 1:
            refresh.ask()
        return None

    monkeypatch.setattr(repo_snapshot.workflow, "execute_activity", record)

    await refresh.run("source-1")

    assert len(calls) == 2


async def test_a_refresh_without_an_event_runs_one_pass(monkeypatch) -> None:
    """No ask means the run ends after its one activity."""
    calls: list[int] = []

    async def record(*_args, **_kwargs):
        """Record the one pass."""
        calls.append(1)
        return None

    monkeypatch.setattr(repo_snapshot.workflow, "execute_activity", record)

    await RepoSnapshotWorkflow().run("source-1")

    assert len(calls) == 1


async def test_a_failure_with_a_pending_event_runs_another_pass(monkeypatch) -> None:
    """A push that arrived during a failed read is not lost with the failure."""
    calls: list[int] = []
    refresh = RepoSnapshotWorkflow()

    async def record(*_args, **_kwargs):
        """Fail once after taking the event's ask, then succeed."""
        calls.append(1)
        if len(calls) == 1:
            refresh.ask()
            raise ActivityError(
                "read failed",
                scheduled_event_id=1,
                started_event_id=2,
                identity="test",
                activity_type="repo_snapshot_refresh",
                activity_id="1",
                retry_state=None,
            )
        return None

    monkeypatch.setattr(repo_snapshot.workflow, "execute_activity", record)

    await refresh.run("source-1")

    assert len(calls) == 2


async def test_a_failure_without_a_pending_event_is_raised(monkeypatch) -> None:
    """No event waits, so the failure must reach Temporal and leave the marker set."""

    async def record(*_args, **_kwargs):
        """Fail the only pass without signaling."""
        raise ActivityError(
            "read failed",
            scheduled_event_id=1,
            started_event_id=2,
            identity="test",
            activity_type="repo_snapshot_refresh",
            activity_id="1",
            retry_state=None,
        )

    monkeypatch.setattr(repo_snapshot.workflow, "execute_activity", record)

    with pytest.raises(ActivityError):
        await RepoSnapshotWorkflow().run("source-1")


async def test_the_workflow_asks_for_the_registered_activity(monkeypatch) -> None:
    """The activity name the workflow asks for is the one the worker registers."""
    names: list[str] = []

    async def record(name, *_args, **_kwargs):
        """Record the activity name the workflow asks for."""
        names.append(name)
        return None

    monkeypatch.setattr(repo_snapshot.workflow, "execute_activity", record)

    await RepoSnapshotWorkflow().run("source-1")

    assert names == ["repo_snapshot_refresh"]
