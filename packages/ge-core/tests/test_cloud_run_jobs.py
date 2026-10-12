"""The Cloud Run job adapter against bodies recorded from the live API on 2026-10-11."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ge_core.adapters.cloud_run_jobs import (
    TIMEOUT,
    CloudRunJobError,
    CloudRunJobs,
    ExecutionState,
)

RECORDED = Path(__file__).parent / "fixtures" / "cloud_run_jobs"
EXECUTION = (
    "projects/general-envs-poc-20260824/locations/us-east1/jobs/"
    "ge-probe-plugin-run/executions/ge-probe-plugin-run-r9xdz"
)


class _Response:
    """A recorded response as `AuthorizedSession` returns it."""

    def __init__(self, name: str) -> None:
        """The response recorded under *name*."""
        recorded = json.loads((RECORDED / f"{name}.json").read_text())
        self.status_code = recorded["status"]
        self._body = recorded["body"]
        self.content = json.dumps(self._body).encode()

    def json(self) -> Any:
        """The recorded body."""
        return self._body


class _Session:
    """Answers each call with the next recorded response and keeps what was sent."""

    def __init__(self, *names: str) -> None:
        """Answer with the responses recorded under *names*, in order."""
        self.responses = [_Response(name) for name in names]
        self.calls: list[tuple[str, str, Any]] = []
        self.timeouts: list[Any] = []

    def request(self, method: str, url: str, json: Any = None, **kw: Any) -> _Response:
        """Record the call and its timeout; return the next recorded response."""
        self.calls.append((method, url, json))
        self.timeouts.append(kw.get("timeout"))
        return self.responses.pop(0)


def _jobs(session: _Session) -> CloudRunJobs:
    """The adapter on the probe's job, over *session*."""
    return CloudRunJobs(
        project="general-envs-poc-20260824",
        region="us-east1",
        job="ge-probe-plugin-run",
        session=session,
    )


async def test_run_sends_the_overrides_and_returns_the_execution_name() -> None:
    """`jobs:run` carries the env and timeout; the operation names the execution."""
    session = _Session("run-short")

    name = await _jobs(session).run({"PLUGIN_RUN": "abc"}, timeout_seconds=3600)

    assert name == EXECUTION
    method, url, body = session.calls[0]
    assert (method, url) == (
        "POST",
        "https://run.googleapis.com/v2/projects/general-envs-poc-20260824/"
        "locations/us-east1/jobs/ge-probe-plugin-run:run",
    )
    assert body == {
        "overrides": {
            "containerOverrides": [{"env": [{"name": "PLUGIN_RUN", "value": "abc"}]}],
            "taskCount": 1,
            "timeout": "3600s",
        }
    }


@pytest.mark.parametrize(
    ("recorded", "state", "message"),
    [
        ("get-long-running", ExecutionState.RUNNING, None),
        ("get-short-final", ExecutionState.SUCCEEDED, None),
        (
            "get-fail-final",
            ExecutionState.FAILED,
            "Task ge-probe-plugin-run-fxhh4-task0 failed with exit code: 1 and "
            "message: The container exited with an error.",
        ),
        ("get-long-final", ExecutionState.CANCELLED, None),
    ],
)
async def test_get_reads_each_recorded_state(
    recorded: str, state: ExecutionState, message: str | None
) -> None:
    """Running until `completionTime`; then whichever count the execution ended with."""
    view = await _jobs(_Session(recorded)).get(EXECUTION)

    assert view is not None
    assert (view.state, view.message) == (state, message)


async def test_get_of_an_unknown_execution_is_none() -> None:
    """A 404 means the execution is gone, not an error."""
    assert await _jobs(_Session("get-missing")).get(EXECUTION) is None


async def test_cancel_of_a_running_execution_posts_cancel() -> None:
    """Cancel posts to the execution's `:cancel`."""
    session = _Session("cancel-long")

    await _jobs(session).cancel(EXECUTION)

    assert session.calls[0][:2] == (
        "POST",
        f"https://run.googleapis.com/v2/{EXECUTION}:cancel",
    )


async def test_cancel_of_a_finished_execution_is_done_not_an_error() -> None:
    """The API refuses to cancel what is no longer running; that is the goal reached."""
    await _jobs(_Session("cancel-finished")).cancel(EXECUTION)


async def test_every_call_is_bounded_by_a_timeout() -> None:
    """CI review (PR 827): `requests` waits forever by default, and a thread stuck on a
    stalled call outlives the activity that started it."""
    session = _Session("run-short", "get-long-running", "cancel-long")
    jobs = _jobs(session)

    await jobs.run({}, timeout_seconds=60)
    await jobs.get(EXECUTION)
    await jobs.cancel(EXECUTION)

    assert session.timeouts == [TIMEOUT] * 3


@pytest.mark.parametrize("call", ["run", "get", "cancel"])
async def test_a_server_error_is_raised_with_its_status(call: str) -> None:
    """A 5xx from any call raises, so the poll retries it instead of reading a state."""
    jobs = _jobs(_Session("unavailable"))
    calls = {
        "run": lambda: jobs.run({}, timeout_seconds=60),
        "get": lambda: jobs.get(EXECUTION),
        "cancel": lambda: jobs.cancel(EXECUTION),
    }

    with pytest.raises(
        CloudRunJobError, match="Cloud Run 503: The service is currently"
    ):
        await calls[call]()


@pytest.mark.parametrize(
    "name",
    [
        f"{EXECUTION}/../../../../secrets/x",
        "projects/other/locations/us-east1/jobs/ge-probe-plugin-run/executions/e",
        "projects/general-envs-poc-20260824/locations/us-east1/jobs/other/executions/e",
        f"{EXECUTION}?alt=media",
        f"{EXECUTION}#x",
        f"{EXECUTION}%2F..%2F..",
        f"{EXECUTION}:cancel",
    ],
)
async def test_an_execution_outside_this_job_is_refused_before_any_call(
    name: str,
) -> None:
    """Only this job's own executions are read or cancelled; nothing else is sent."""
    session = _Session()

    with pytest.raises(ValueError, match="not an execution of"):
        await _jobs(session).get(name)
    with pytest.raises(ValueError, match="not an execution of"):
        await _jobs(session).cancel(name)
    assert session.calls == []
