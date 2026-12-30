"""The Cloud Run job adapter against bodies recorded from the live API on 2026-10-11."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ge_core.adapters.cloud_run_jobs import (
    TIMEOUT,
    CloudRunJobError,
    CloudRunJobs,
    ExecutionState,
    JobShape,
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


async def _ignore(shape: JobShape) -> None:
    """A launch recorder that keeps nothing."""


async def test_image_reads_the_release_image_from_the_template() -> None:
    """The Batch lane runs the image each release sets on this template."""
    session = _Session("job-get")
    image = await _jobs(session).image()
    assert image.startswith("us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/")
    assert session.calls[0][0] == "GET"


async def test_run_records_the_templates_shape_before_starting() -> None:
    """The recorder sees the job's own CPU and memory (recorded 2026-10-18) first."""
    session = _Session("job-get", "run-short")
    seen: list[tuple[JobShape, int]] = []

    async def record(shape: JobShape) -> None:
        """Keep the shape and how many calls preceded it."""
        seen.append((shape, len(session.calls)))

    await _jobs(session).run({}, timeout_seconds=60, record=record)

    ((shape, calls),) = seen
    assert (shape.vcpus, shape.memory_mib, shape.region) == (
        Decimal(2),
        8192,
        "us-east1",
    )
    assert calls == 1  # only the template read happened before the record
    assert [call[0] for call in session.calls] == ["GET", "POST"]


async def test_a_books_failure_never_refuses_the_launch() -> None:
    """A 503 on the template read (recorded) or a failing recorder still runs."""
    session = _Session("unavailable", "run-short")

    async def broken(shape: JobShape) -> None:
        """A recorder whose database is down."""
        raise RuntimeError("books down")

    name = await _jobs(session).run({}, timeout_seconds=60, record=_ignore)
    assert name and [call[0] for call in session.calls] == ["GET", "POST"]
    session = _Session("job-get", "run-short")
    assert await _jobs(session).run({}, timeout_seconds=60, record=broken)


async def test_get_reads_the_executions_own_times() -> None:
    """A finished plugin-run execution (recorded 2026-10-18) carries start and end."""
    view = await _jobs(_Session("get-plugin-run-final")).get(EXECUTION)

    assert view is not None and view.state is ExecutionState.SUCCEEDED
    assert view.start_time == datetime(2026, 10, 17, 18, 34, 45, 495914, tzinfo=UTC)
    assert view.completion_time == datetime(
        2026, 10, 17, 18, 40, 13, 910681, tzinfo=UTC
    )


async def test_run_sends_the_overrides_and_returns_the_execution_name() -> None:
    """`jobs:run` carries the env and timeout; the operation names the execution."""
    session = _Session("job-get", "run-short")

    name = await _jobs(session).run(
        {"PLUGIN_RUN": "abc"}, timeout_seconds=3600, record=_ignore
    )

    assert name == EXECUTION
    method, url, body = session.calls[1]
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
    session = _Session("job-get", "run-short", "get-long-running", "cancel-long")
    jobs = _jobs(session)

    await jobs.run({}, timeout_seconds=60, record=_ignore)
    await jobs.get(EXECUTION)
    await jobs.cancel(EXECUTION)

    assert session.timeouts == [TIMEOUT] * 4


@pytest.mark.parametrize("call", ["run", "get", "cancel"])
async def test_a_server_error_is_raised_with_its_status(call: str) -> None:
    """A 5xx from any call raises, so the poll retries it instead of reading a state."""
    # `run` reads the template first; its own `:run` POST is the call that fails.
    jobs = _jobs(_Session(*(["job-get"] if call == "run" else []), "unavailable"))
    calls = {
        "run": lambda: jobs.run({}, timeout_seconds=60, record=_ignore),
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


async def test_an_unreadable_template_still_records_the_execution_unpriced() -> None:
    """PR 1048 review: a 503 on the template read records the attempt with no shape,
    so its close still lands and the estimate says unpriced."""
    session = _Session("unavailable", "run-short")
    seen: list[JobShape] = []

    async def record(shape: JobShape) -> None:
        """Keep the shape the launch was recorded with."""
        seen.append(shape)

    await _jobs(session).run({}, timeout_seconds=60, record=record)

    ((shape,),) = [seen]
    assert (shape.region, shape.vcpus, shape.memory_mib) == ("us-east1", None, None)


def _page(*names: str, token: str = "") -> _Response:
    """A listing page whose items are recorded execution bodies (the listing returns the
    same resource as a get), with the next page's token when *token* is set."""
    return _listing(
        *(
            json.loads((RECORDED / f"{name}.json").read_text())["body"]
            for name in names
        ),
        token=token,
    )


def _listing(*items: dict[str, Any], token: str = "") -> _Response:
    """A listing page of *items*, with the next page's token when *token* is set."""
    response = _Response("get-fail-final")
    body: dict[str, Any] = {"executions": list(items)}
    if token:
        body["nextPageToken"] = token
    response._body, response.content = body, json.dumps(body).encode()
    return response


async def test_executions_pages_until_every_wanted_one_is_found() -> None:
    """R8: the reconcile lists the job once; it stops paging when all wanted are found,
    and states are read as `get` reads them."""
    session = _Session()
    session.responses = [
        _page("get-fail-final", token="next/page"),
        _page("get-long-running"),
        _page("get-short-final"),
    ]
    running = (
        "projects/general-envs-poc-20260824/locations/us-east1/jobs/"
        "ge-probe-plugin-run/executions/ge-probe-plugin-run-mzhdq"
    )
    failed = (
        "projects/general-envs-poc-20260824/locations/us-east1/jobs/"
        "ge-probe-plugin-run/executions/ge-probe-plugin-run-fxhh4"
    )

    found = await _jobs(session).executions({running, failed})

    assert found[running].state is ExecutionState.RUNNING
    assert found[failed].state is ExecutionState.FAILED
    assert [url for _, url, _ in session.calls] == [
        f"https://run.googleapis.com/v2/{running.split('/executions/')[0]}"
        "/executions?pageSize=100",
        f"https://run.googleapis.com/v2/{running.split('/executions/')[0]}"
        "/executions?pageSize=100&pageToken=next%2Fpage",
    ]


async def test_an_unlisted_execution_is_absent_and_wanting_none_calls_nothing() -> None:
    """A vanished execution is simply missing, and wanting none costs no call."""
    session = _Session()
    session.responses = [_page("get-fail-final")]
    assert await _jobs(session).executions({EXECUTION}) == {}
    assert len(session.calls) == 1
    assert await _jobs(_Session()).executions(set()) == {}


#: The attempt a lost launch was filed under, and when its record was written.
KEY = "task_qa:s1:2"
JOB = EXECUTION.split("/executions/")[0]


def _listed(execution_id: str, created: str, key: str = "") -> dict[str, Any]:
    """A recorded execution renamed and dated *created*; its `:run` env carries the
    attempt marker when *key* is set, as listed ones do (checked live 2026-12-05)."""
    body = json.loads((RECORDED / "get-short-final.json").read_text())["body"]
    body["name"], body["createTime"] = f"{JOB}/executions/{execution_id}", created
    if key:
        env = body["template"]["containers"][0]["env"]
        env.append({"name": "GE_USAGE_ATTEMPT", "value": key})
    return body


async def test_run_marks_the_execution_with_only_its_attempt_key() -> None:
    """STA-456: the `:run` env adds one marker, the key the recorder filed the attempt
    under, so a launch whose response is lost can still be found."""
    session = _Session("job-get", "run-short")

    async def record(shape: JobShape) -> str:
        """File the attempt under one key."""
        return KEY

    await _jobs(session).run({"PLUGIN_RUN": "abc"}, timeout_seconds=60, record=record)

    env = session.calls[1][2]["overrides"]["containerOverrides"][0]["env"]
    assert env == [
        {"name": "PLUGIN_RUN", "value": "abc"},
        {"name": "GE_USAGE_ATTEMPT", "value": KEY},
    ]


async def test_launched_finds_the_execution_marked_with_its_attempt_key() -> None:
    """A lost launch is the newest execution carrying its own key; one marked for
    another attempt is passed over."""
    session = _Session()
    session.responses = [
        _listing(
            _listed("ge-probe-plugin-run-new01", "2026-10-11T23:40:00Z"),
            _listed(
                "ge-probe-plugin-run-oth01", "2026-10-11T23:39:00Z", "task_qa:s9:1"
            ),
            token="p2",
        ),
        _listing(_listed("ge-probe-plugin-run-our01", "2026-10-11T23:34:00Z", KEY)),
    ]

    found = await _jobs(session).launched(KEY)

    assert found == f"{JOB}/executions/ge-probe-plugin-run-our01"
    assert len(session.calls) == 2


async def test_launched_reads_the_listing_to_its_end() -> None:
    """STA-505: Cloud Run's `createTime` is not happens-before ordered, so an older page
    does not end the search; the execution marked on the last page is found."""
    session = _Session()
    session.responses = [
        _listing(
            _listed("ge-probe-plugin-run-new01", "2026-10-11T23:40:00Z"), token="p2"
        ),
        _listing(
            _listed("ge-probe-plugin-run-new02", "2026-10-11T23:36:00Z"),
            _listed("ge-probe-plugin-run-old01", "2026-10-11T23:30:00Z"),
            token="p3",
        ),
        _listing(_listed("ge-probe-plugin-run-old02", "2026-10-11T23:20:00Z", KEY)),
    ]

    found = await _jobs(session).launched(KEY)

    assert found == f"{JOB}/executions/ge-probe-plugin-run-old02"
    assert [url for _, url, _ in session.calls] == [
        f"https://run.googleapis.com/v2/{JOB}/executions?pageSize=100",
        f"https://run.googleapis.com/v2/{JOB}/executions?pageSize=100&pageToken=p2",
        f"https://run.googleapis.com/v2/{JOB}/executions?pageSize=100&pageToken=p3",
    ]


async def test_launched_stops_at_the_last_page_when_no_execution_carries_the_key() -> (
    None
):
    """A last page with no next token ends the search, even when every execution on it
    is newer than the attempt and none carries its key."""
    session = _Session()
    session.responses = [
        _listing(_listed("ge-probe-plugin-run-new01", "2026-10-11T23:40:00Z")),
    ]

    assert await _jobs(session).launched(KEY) is None
    assert len(session.calls) == 1


async def test_ambient_credentials_resolve_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even the first GET after a waiter restart must leave the loop free."""
    session = _Session("get-short-final")
    jobs = _jobs(session)
    threads: list[int] = []

    def authorize() -> _Session:
        """Record the thread that resolves the session on first use."""
        threads.append(threading.get_ident())
        return session

    monkeypatch.setattr(jobs, "_authorized", authorize)
    await jobs.get(EXECUTION)
    assert threads and threading.get_ident() not in threads


async def test_template_launch_uses_invoker_and_requires_its_own_execution() -> None:
    """A single unmodified launch must identify the job that later GETs will read."""
    for completed in (False, True):
        session = _Session("run-short")
        body = session.responses[0]._body
        if completed:
            body["done"] = True
            body["response"] = body.pop("metadata")
        name = await _jobs(session).run_template()
        assert session.calls == [
            ("POST", f"https://run.googleapis.com/v2/{JOB}:run", {})
        ]
        assert name == EXECUTION

    for invalid in (
        {},
        {"metadata": {"name": EXECUTION + "/other"}},
        {"metadata": {"name": EXECUTION.replace("us-east1", "us-west1")}},
        {"response": {"name": EXECUTION}},
        {"metadata": {"name": EXECUTION}, "done": True, "error": {"code": 13}},
        {
            "metadata": {"name": EXECUTION},
            "done": True,
            "response": {"name": EXECUTION + "-other"},
        },
    ):
        session = _Session("run-short")
        session.responses[0]._body = invalid
        with pytest.raises((ValueError, CloudRunJobError)):
            await _jobs(session).run_template()
        assert len(session.calls) == 1


async def test_run_uses_another_project_and_region() -> None:
    """A Cloud Run launch addresses the configured project and carries its order."""
    session = _Session("job-get", "run-short")
    jobs = CloudRunJobs(
        project="other-proj-123",
        region="us-central1",
        job="plugin-run",
        session=session,
    )
    await jobs.run({"PLUGIN_RUN": "fixture"}, timeout_seconds=60, record=_ignore)
    method, url, body = session.calls[1]
    assert method == "POST"
    assert (
        url
        == "https://run.googleapis.com/v2/projects/other-proj-123/locations/us-central1/jobs/plugin-run:run"
    )
    assert body["overrides"]["containerOverrides"] == [
        {"env": [{"name": "PLUGIN_RUN", "value": "fixture"}]}
    ]
