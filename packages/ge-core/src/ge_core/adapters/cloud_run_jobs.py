"""Start, read and cancel executions of one Cloud Run job through the Admin API v2;
shapes as recorded live on 2026-10-11 (`tests/fixtures/cloud_run_jobs`)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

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


class CloudRunJobError(RuntimeError):
    """The API refused a call, named by its status and message."""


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
        response = await asyncio.to_thread(
            self._authorized().request, method, url, json=body, timeout=TIMEOUT
        )
        return response.status_code, response.json() if response.content else {}

    async def run(self, env: Mapping[str, str], *, timeout_seconds: int) -> str:
        """Start one execution with *env* added to the container; its name."""
        overrides = {
            "containerOverrides": [
                {"env": [{"name": key, "value": value} for key, value in env.items()]}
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

    def _execution(self, name: str) -> str:
        """*name* when it is one of this job's executions; anything else is refused."""
        prefix = f"{self._job}/executions/"
        tail = name.removeprefix(prefix)
        if tail == name or _EXECUTION_ID.fullmatch(tail) is None:
            raise ValueError(f"{name!r} is not an execution of {self._job}")
        return name

    async def get(self, name: str) -> ExecutionView | None:
        """Execution *name* as it stands; None when the API no longer has it."""
        status, body = await self._call("GET", f"{API}/{self._execution(name)}")
        if status == 404:
            return None
        if status != 200:
            raise _error(status, body)
        if not body.get("completionTime"):
            return ExecutionView(name, ExecutionState.RUNNING)
        if body.get("succeededCount"):
            return ExecutionView(name, ExecutionState.SUCCEEDED)
        if body.get("cancelledCount"):
            return ExecutionView(name, ExecutionState.CANCELLED)
        completed: dict[str, Any] = next(
            (c for c in body.get("conditions") or [] if c.get("type") == "Completed"),
            {},
        )
        return ExecutionView(name, ExecutionState.FAILED, completed.get("message"))

    async def cancel(self, name: str) -> None:
        """Stop execution *name*; one that already ended counts as stopped."""
        execution = self._execution(name)
        status, body = await self._call("POST", f"{API}/{execution}:cancel", {})
        error = body.get("error") or {}
        if status == 200 or error.get("status") in ("FAILED_PRECONDITION", "NOT_FOUND"):
            return
        raise _error(status, body)


def _error(status: int, body: Any) -> CloudRunJobError:
    """The refusal in words: its status and the API's message."""
    error = (body or {}).get("error") or {}
    return CloudRunJobError(
        f"Cloud Run {status}: {error.get('message') or 'no message'}"
    )
