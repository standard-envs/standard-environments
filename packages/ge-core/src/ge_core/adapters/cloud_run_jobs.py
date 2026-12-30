"""Start, read and cancel executions of one Cloud Run job through the Admin API v2;
shapes as recorded live on 2026-10-11 (`tests/fixtures/cloud_run_jobs`)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

logger = logging.getLogger(__name__)
API = "https://run.googleapis.com/v2"
SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
#: Connect and read seconds per request: a stalled call frees its thread and is retried.
TIMEOUT = (10, 60)
#: An execution id as Cloud Run names one; nothing that could reshape the URL.
_EXECUTION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class ExecutionState(StrEnum):
    """Where one execution stands."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class ExecutionView:
    """One execution's state, and the API's reason when it failed."""

    name: str
    state: ExecutionState
    message: str | None = None
    #: When its task started and when it finished, as the API reports them.
    start_time: datetime | None = None
    completion_time: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobShape:
    """What one execution of the job is given, read from the job's own template."""

    job: str
    region: str
    vcpus: Decimal | None
    memory_mib: int | None
    #: A Batch plugin run names its lane, machine and disk; Cloud Run leaves them unset.
    lane: str | None = None
    machine_type: str | None = None
    boot_disk_gib: int | None = None
    #: A Batch plugin run's VM is created with a public address.
    external_ip: bool = False


#: Writes the usage record for an execution about to start and returns the attempt key
#: it used; it checks nothing.
LaunchRecorder = Callable[[JobShape], Awaitable[str | None]]
#: The env var an execution carries its usage attempt key in, for `launched` (STA-456).
ATTEMPT_ENV = "GE_USAGE_ATTEMPT"


class CloudRunJobError(RuntimeError):
    """The API refused a call, named by its status and message."""


class ExecutionListing(Protocol):
    """What a reconcile reads of Cloud Run."""

    async def executions(self, wanted: Collection[str]) -> dict[str, ExecutionView]:
        """The *wanted* executions the job still lists."""
        ...


class _Session(Protocol):
    """The part of `google.auth.transport.requests.AuthorizedSession` this uses."""

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        """Send one authorized request."""
        ...


class CloudRunJobs:
    """One job's executions: `run` with overrides, `get`, `cancel`."""

    def __init__(
        self, *, project: str, region: str, job: str, session: _Session | None = None
    ) -> None:
        """One job, called through *session* (a fresh authorized one when None)."""
        self._job = f"projects/{project}/locations/{region}/jobs/{job}"
        self._job_id, self._region = job, region
        self._session = session

    def _authorized(self) -> _Session:
        """The session, made from the ambient credentials on first use."""
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            credentials, _ = google.auth.default(scopes=list(SCOPES))
            session: _Session = AuthorizedSession(credentials)
            self._session = session
            return session
        return self._session

    async def _call(self, method: str, url: str, body: Any = None) -> tuple[int, Any]:
        """One request off the event loop: its status and decoded body."""

        def request() -> tuple[int, Any]:
            """Resolve ambient credentials on the same thread as the request."""
            response = self._authorized().request(
                method, url, json=body, timeout=TIMEOUT
            )
            return response.status_code, response.json() if response.content else {}

        return await asyncio.to_thread(request)

    async def shape(self) -> JobShape:
        """The CPU and memory the job's template gives each execution."""
        status, body = await self._call("GET", f"{API}/{self._job}")
        if status != 200:
            raise _error(status, body)
        containers = (body.get("template") or {}).get("template", {}).get("containers")
        limits = ((containers or [{}])[0].get("resources") or {}).get("limits") or {}
        return JobShape(
            self._job_id,
            self._region,
            _cpus(limits.get("cpu")),
            _memory_mib(limits.get("memory")),
        )

    async def image(self) -> str:
        """The image the job's template runs, which each release sets (`deploy.yml`)."""
        status, body = await self._call("GET", f"{API}/{self._job}")
        if status != 200:
            raise _error(status, body)
        containers = (body.get("template") or {}).get("template", {}).get("containers")
        return str((containers or [{}])[0]["image"])

    async def run(
        self,
        env: Mapping[str, str],
        *,
        timeout_seconds: int,
        record: LaunchRecorder,
    ) -> str:
        """Record the launch, then start one execution with *env* and its attempt key
        added; its name. A failed record is logged, never a refused launch."""
        try:
            shape = await self.shape()
        except Exception:  # noqa: BLE001 -- an unknown shape is recorded unpriced
            logger.warning("template unreadable for %s", self._job, exc_info=True)
            shape = JobShape(self._job_id, self._region, None, None)
        attempt_key = None
        try:
            attempt_key = await record(shape)
        except Exception:  # noqa: BLE001 -- the usage books never refuse a launch
            logger.warning("usage record failed for %s", self._job, exc_info=True)
        marked = {**env, ATTEMPT_ENV: attempt_key} if attempt_key else dict(env)
        overrides = {
            "containerOverrides": [
                {
                    "env": [
                        {"name": key, "value": value} for key, value in marked.items()
                    ]
                }
            ],
            "taskCount": 1,
            "timeout": f"{timeout_seconds}s",
        }
        status, body = await self._call(
            "POST", f"{API}/{self._job}:run", {"overrides": overrides}
        )
        if status != 200:
            raise _error(status, body)
        return str(body["metadata"]["name"])

    async def run_template(self) -> str:
        """Invoke the configured template and return its exact execution name."""
        status, operation = await self._call("POST", f"{API}/{self._job}:run", {})
        if status != 200 or operation.get("error"):
            raise _error(status, operation)
        metadata = (operation.get("metadata") or {}).get("name")
        response = (operation.get("response") or {}).get("name")
        if response and (
            not operation.get("done") or metadata and metadata != response
        ):
            raise ValueError("Cloud Run returned inconsistent execution names")
        name = metadata or response
        if not isinstance(name, str):
            raise ValueError("Cloud Run returned no execution name")
        return self.execution_name(name)

    def execution_name(self, name: str) -> str:
        """*name* when it is one of this job's executions; anything else is refused."""
        prefix = f"{self._job}/executions/"
        tail = name.removeprefix(prefix)
        if tail == name or _EXECUTION_ID.fullmatch(tail) is None:
            raise ValueError(f"{name!r} is not an execution of {self._job}")
        return name

    async def get(self, name: str) -> ExecutionView | None:
        """Execution *name* as it stands; None when the API no longer has it."""
        status, body = await self._call("GET", f"{API}/{self.execution_name(name)}")
        if status == 404:
            return None
        if status != 200:
            raise _error(status, body)
        return _view(name, body)

    async def executions(self, wanted: Collection[str]) -> dict[str, ExecutionView]:
        """The *wanted* executions found in the job's listing, paging until all are
        found; one the API no longer lists is absent from the result."""
        found: dict[str, ExecutionView] = {}
        token = ""
        while len(found) < len(set(wanted)):
            body = await self._page(token)
            for item in body.get("executions") or []:
                if item.get("name") in wanted:
                    found[item["name"]] = _view(item["name"], item)
            if not (token := body.get("nextPageToken") or ""):
                break
        return found

    async def launched(self, attempt_key: str) -> str | None:
        """The execution whose env carries *attempt_key*, found by reading the listing
        to its end (STA-505)."""
        # Review (STA-505): no early stop or cap. Cloud Run does not set `createTime` in
        # happens-before order, so an older page may precede the marked one.
        # The walk runs only when finish lost its handle, and dev's whole listing (238
        # executions, about 3 pages) read in 2.0 s; no incident backs a cap (Code 12).
        token = ""
        while True:
            body = await self._page(token)
            for item in body.get("executions") or []:
                if _marked(item, attempt_key):
                    return str(item["name"])
            if not (token := body.get("nextPageToken") or ""):
                return None

    async def _page(self, token: str) -> dict[str, Any]:
        """One page of the job's executions, newest first, starting at *token*."""
        query = "?pageSize=100" + (
            f"&pageToken={quote(token, safe='')}" if token else ""
        )
        status, body = await self._call("GET", f"{API}/{self._job}/executions{query}")
        if status != 200:
            raise _error(status, body)
        return dict(body)

    async def cancel(self, name: str) -> None:
        """Stop execution *name*; one that already ended counts as stopped."""
        execution = self.execution_name(name)
        status, body = await self._call("POST", f"{API}/{execution}:cancel", {})
        error = body.get("error") or {}
        if status == 200 or error.get("status") in ("FAILED_PRECONDITION", "NOT_FOUND"):
            return
        raise _error(status, body)


def _view(name: str, body: dict[str, Any]) -> ExecutionView:
    """One execution's state from its resource body."""
    start = _timestamp(body.get("startTime"))
    end = _timestamp(body.get("completionTime"))
    if not body.get("completionTime"):
        return ExecutionView(
            name, ExecutionState.RUNNING, start_time=start, completion_time=end
        )
    if body.get("succeededCount"):
        return ExecutionView(
            name, ExecutionState.SUCCEEDED, start_time=start, completion_time=end
        )
    if body.get("cancelledCount"):
        return ExecutionView(
            name, ExecutionState.CANCELLED, start_time=start, completion_time=end
        )
    completed: dict[str, Any] = next(
        (c for c in body.get("conditions") or [] if c.get("type") == "Completed"),
        {},
    )
    return ExecutionView(
        name, ExecutionState.FAILED, completed.get("message"), start, end
    )


def _marked(body: dict[str, Any], attempt_key: str) -> bool:
    """Whether the execution's `:run` env carries *attempt_key* as its marker."""
    containers = (body.get("template") or {}).get("containers") or []
    return any(
        var.get("name") == ATTEMPT_ENV and var.get("value") == attempt_key
        for container in containers
        for var in container.get("env") or []
    )


def _timestamp(raw: object) -> datetime | None:
    """An API timestamp (`2026-10-17T18:34:45.495914Z`), or None."""
    return datetime.fromisoformat(raw) if isinstance(raw, str) and raw else None


def _cpus(raw: object) -> Decimal | None:
    """A CPU limit (`2`, `1000m`) in vCPUs."""
    if not isinstance(raw, str) or not raw:
        return None
    return Decimal(raw[:-1]) / 1000 if raw.endswith("m") else Decimal(raw)


_MEMORY_UNITS = {
    "Ki": 1 / 1024,
    "Mi": 1,
    "Gi": 1024,
    "M": 1e6 / 2**20,
    "G": 1e9 / 2**20,
}


def _memory_mib(raw: object) -> int | None:
    """A memory limit (`8Gi`, `512Mi`, `4G`) in MiB."""
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"([0-9.]+)(Ki|Mi|Gi|M|G)", raw)
    if match is None:
        return None
    return round(float(match[1]) * _MEMORY_UNITS[match[2]])


def _error(status: int, body: Any) -> CloudRunJobError:
    """The refusal in words: its status and the API's message."""
    error = (body or {}).get("error") or {}
    return CloudRunJobError(
        f"Cloud Run {status}: {error.get('message') or 'no message'}"
    )
