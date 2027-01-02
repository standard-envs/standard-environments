"""The refinement service's reads and presses for one signed-in person (ADR-0086)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

import httpx
from fastapi import HTTPException, status
from pydantic import TypeAdapter, ValidationError
from pydantic_core import from_json

from ge_api.services import refinement_claim
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.settings import ApiSettings
from ge_cloud_run_identity import CloudRunIdentityTokenProvider

logger = logging.getLogger(__name__)

UNAVAILABLE = "Refinement is unavailable. Try again later."
NO_SUCH_ARTIFACT = "Eval artifact not found"
ARTIFACT_CONFLICTS = (
    "request_conflict",
    "artifact_unavailable",
    "artifact_in_use",
    "revision_changed",
)
_PACK_UPLOAD_REFUSALS = {
    401: ("claim_refused", "claim_expired"),
    403: ("owner_only",),
    404: ("not_found",),
    409: (
        "request_conflict",
        "artifact_conflict",
        "artifact_unavailable",
        "artifact_in_use",
        "upload_expired",
        "upload_incomplete",
    ),
    413: ("archive_too_large",),
    422: ("bad_request",),
    503: ("unavailable",),
}
_PACK_DIGEST = re.compile(r"[0-9a-f]{64}")
NO_SUCH_LOGS = "Refinement logs not found"
BAD_LOG_SELECTOR = "Invalid refinement logs selector"
#: For a press no claim could be made for. The page shows it word for word.
NOT_SENT = "Refinement is unavailable, so nothing was sent. Try again later."
#: For Google's token, then the call, as `LiteLlmProxyClient` gives each of its two.
#: A press that can start work has none: it is answered once a machine is asked for.
STEP_SECONDS = 10.0
#: For a refusal that gives no sentence a page can show.
NOT_ACCEPTED = "Refinement could not do this. Reload the page and try again."
#: Names what a press changed: the workflow, then each round whose own page changed.
_CHANGED = "X-Refinement-Changed"
#: A second line, a traceback, a Windows path or a word that begins as a path does.
_NOT_A_SENTENCE = re.compile(r"[\r\n\\]|Traceback|(?<!\w)(?:~|\.{1,2})?/\S")
#: A task's file that is on the list and that the service's bucket no longer has.
_FILE_GONE = "This file is no longer kept."
#: What the service calls a claim it refuses: a wrong key, or a wrong clock.
_CLAIM_CODES = ("claim_refused", "claim_expired")
VERSION_CONFLICT_CODES = ("newer_version", "different_form")
_PROBLEM_NAME = re.compile(r"[a-z_]+(?:\.[a-z_]+)?")


class _NoAnswer(Exception):
    """Why a call gave nothing to show, in words of this module's own."""


@dataclass(frozen=True)
class OpenArchive:
    """An open tar stream whose *pieces* raises if the transfer breaks off."""

    pieces: AsyncIterator[bytes]
    #: Hangs up, whether or not all of it came.
    aclose: Callable[[], Awaitable[None]]


class _LogActivity(TypedDict):
    """One redacted activity line from a refinement phase."""

    phase: Literal["plan", "build"]
    text: str


class _LogProgress(_LogActivity):
    """One timestamped progress line from a refinement phase."""

    at: str


class _LogBatch(TypedDict):
    """Batch state and timestamps supplied when the job is available."""

    state: str
    timestamps: dict[str, str]
    created_at: NotRequired[str]


class _RefinementLogs(TypedDict):
    """One refinement's progress, redacted activity and optional Batch details."""

    progress: list[_LogProgress]
    activity: list[_LogActivity]
    batch: NotRequired[_LogBatch]


class _LogsDocument(TypedDict):
    """The response fields the app expects from the Logs endpoint."""

    format: int
    refinement_logs: _RefinementLogs


_LOGS_DOCUMENT: TypeAdapter[_LogsDocument] = TypeAdapter(_LogsDocument)


class RefinementService:
    """The service *settings* names, asked with Google's token and a signed claim."""

    def __init__(
        self, settings: ApiSettings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """Say once, here, when a deployed service would be called with no token."""
        self._url = settings.refinement_service_url.rstrip("/")
        self._private_key = settings.refinement_claim_private_key
        self._transport = transport
        audience = settings.refinement_service_audience
        self._google_token = (
            CloudRunIdentityTokenProvider(audience) if audience else None
        )
        if self._url.startswith("https://") and not audience:
            logger.warning(
                "GE_API_REFINEMENT_SERVICE_AUDIENCE is empty, so calls to the "
                "refinement service carry no Google token"
            )

    async def read(
        self,
        viewer_id: str,
        workflows: OwnedWorkflows,
        path: str,
        params: dict[str, str | int | list[str]] | None = None,
        *,
        missing: str | None = None,
        refusable: bool = False,
        body: dict[str, Any] | None = None,
        may_act: bool | None = None,
        unprocessable: bool = False,
    ) -> dict[str, Any]:
        """Read signed records, using POST when the read takes a body.
        Missing records get 404; *refusable* passes a 409's sentence on."""
        try:
            headers = await self._headers(viewer_id, workflows, may_act=may_act)
            if body is None:
                reply = await self._call("GET", path, headers, params=params)
            else:
                reply = await self._call(
                    "POST", path, headers, params=params, json=body
                )
            codes = []
            if refusable:
                codes.append(httpx.codes.CONFLICT)
            if unprocessable:
                codes.append(httpx.codes.UNPROCESSABLE_ENTITY)
            _refuse(reply, missing, *codes)
            return _records(reply)
        except _NoAnswer as exc:
            raise _unavailable(workflows, exc) from None

    async def preview(
        self,
        owner_id: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        missing: str,
    ) -> dict[str, Any]:
        """What the service works out for an owner and does not store. Always a POST
        that may not act; *missing* as a 404, a 409/422 sentence, or 503."""
        owned = OwnedWorkflows(owner_id, ())
        try:
            headers = await self._headers(owner_id, owned, may_act=False)
            reply = await self._call("POST", path, headers, json=body or {})
            _refuse(
                reply,
                missing,
                httpx.codes.CONFLICT,
                httpx.codes.UNPROCESSABLE_ENTITY,
            )
            return _records(reply)
        except _NoAnswer as exc:
            raise _unavailable(owned, exc) from None

    async def read_logs(
        self, owner_id: str, workflow_id: UUID, params: dict[str, str]
    ) -> dict[str, Any]:
        """Read one workflow's refinement logs under an acting owner claim."""
        workflow = OwnedWorkflows(owner_id, (workflow_id,))
        try:
            headers = await self._headers(owner_id, workflow)
            reply = await self._call(
                "GET",
                f"/v1/workflows/{workflow_id}/refinement-logs",
                headers,
                params=params,
            )
            code, detail = {
                status.HTTP_403_FORBIDDEN: (
                    "owner_only",
                    "Refinement logs are owner-only",
                ),
                status.HTTP_404_NOT_FOUND: ("not_found", NO_SUCH_LOGS),
                status.HTTP_422_UNPROCESSABLE_CONTENT: (
                    "bad_request",
                    BAD_LOG_SELECTOR,
                ),
            }.get(reply.status_code, (None, None))
            if code is not None and _refusal_body(reply).get("error") == code:
                raise HTTPException(reply.status_code, detail)
            return _logs_records(reply)
        except _NoAnswer as exc:
            raise _unavailable(workflow, exc) from None

    async def file(
        self,
        viewer_id: str,
        workflows: OwnedWorkflows,
        path: str,
        *,
        missing: str,
    ) -> bytes:
        """The file at *path* byte for byte, 404 with *missing* for none, or 503."""
        try:
            headers = await self._headers(viewer_id, workflows)
            reply = await self._call("GET", path, headers)
            _refuse_missing(reply, missing)
            if reply.status_code != httpx.codes.OK:
                raise _NoAnswer(f"status {reply.status_code}")
            return reply.content
        except _NoAnswer as exc:
            raise _unavailable(workflows, exc) from None

    async def write(
        self,
        viewer_id: str,
        workflows: OwnedWorkflows,
        path: str,
        body: dict[str, Any] | None,
        changed: Callable[[list[str]], Awaitable[None]],
        *,
        unhurried: bool = False,
        missing: str | None = None,
        team_problems: bool = False,
        artifact_write: bool = False,
        gzip_body: AsyncIterator[bytes] | None = None,
        notify_on_ok: bool = False,
        method: Literal["POST", "PUT", "DELETE"] = "POST",
        may_act: bool | None = None,
        conflict_version: bool = False,
    ) -> dict[str, Any]:
        """The service's records after a press, a 402/409/422 sentence, *missing*
        as a 404, or 503. *changed* gets the rounds to tell, if done."""
        try:
            headers = await self._headers(viewer_id, workflows, may_act=may_act)
        except _NoAnswer as exc:
            raise _unavailable(workflows, exc, NOT_SENT) from None
        try:
            if gzip_body is None:
                reply = await self._call(
                    method, path, headers, unhurried=unhurried, json=body
                )
            else:
                headers["Content-Type"] = "application/gzip"
                reply = await self._call(
                    method, path, headers, unhurried=True, content=gzip_body
                )
        except _NoAnswer as exc:
            # It may have been done. If this notice fails too, the 503 turns 500, which
            # the pages say the same of.
            await changed([])
            raise _unavailable(workflows, exc) from None
        named = reply.headers.get(_CHANGED)
        if named is not None:
            # The first name is the workflow or subject, followed by any rounds.
            await changed([name.strip() for name in named.split(",")[1:]])
        elif (notify_on_ok and reply.status_code == httpx.codes.OK) or (
            reply.status_code >= httpx.codes.INTERNAL_SERVER_ERROR
        ):
            await changed([])
        if gzip_body is not None:
            _refuse(reply, missing, 401, 403, 413)
        # Review note: a 404 is not passed on. The service gives it for an address it
        # does not have too, so "not found" could be said of a run that is there.
        if reply.status_code in (
            httpx.codes.PAYMENT_REQUIRED,
            httpx.codes.CONFLICT,
            httpx.codes.UNPROCESSABLE_ENTITY,
        ):
            said = _refusal_body(reply)
            detail = _public_sentence(said.get("summary"))
            if reply.status_code == httpx.codes.CONFLICT:
                error = said.get("error")
                version = said.get("version")
                if artifact_write and error in ARTIFACT_CONFLICTS:
                    raise HTTPException(reply.status_code, error)
                if (conflict_version and error in VERSION_CONFLICT_CODES) or (
                    artifact_write and error == "newer_version" and type(version) is int
                ):
                    conflict: dict[str, Any] = {"error": error, "summary": detail}
                    if type(version) is int:
                        conflict["version"] = version
                    raise HTTPException(reply.status_code, conflict)
            if team_problems and reply.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
                raise HTTPException(reply.status_code, _team_refusal(said, detail))
            raise HTTPException(reply.status_code, detail)
        _refuse_missing(reply, missing)
        try:
            return _records(reply)
        except _NoAnswer as exc:
            if (
                not notify_on_ok
                and named is None
                and reply.status_code == httpx.codes.OK
            ):
                await changed([])
            raise _unavailable(workflows, exc) from None

    async def write_pack_upload(
        self,
        owner: OwnedWorkflows,
        path: str,
        body: bytes,
        *,
        changed: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Forward control JSON and notify on commit or an ambiguous finalize."""
        try:
            headers = await self._headers(owner.owner_id, owner)
        except _NoAnswer as exc:
            raise _unavailable(owner, exc, NOT_SENT) from None
        headers["Content-Type"] = "application/json"
        try:
            reply = await self._call(
                "POST", path, headers, unhurried=changed is not None, content=body
            )
        except _NoAnswer as exc:
            if changed is not None:
                await changed()
            raise _unavailable(owner, exc) from None

        notified = changed is not None and (
            reply.headers.get(_CHANGED) == "evals"
            or reply.status_code >= httpx.codes.INTERNAL_SERVER_ERROR
        )
        if notified and changed is not None:
            await changed()
        _refuse_pack_upload(reply)
        try:
            return _records(reply)
        except _NoAnswer as exc:
            if changed is not None and not notified and reply.status_code == 200:
                await changed()
            raise _unavailable(owner, exc) from None

    async def read_each(
        self, viewer_id: str, parts: Sequence[OwnedWorkflows], path: str
    ) -> list[dict[str, Any]]:
        """What `read` gives for each of *parts*, in their order, up to the first that
        fails. One call follows another, so a long list never has two open."""
        return [await self.read(viewer_id, part, path) for part in parts]

    async def archive(self, workflows: OwnedWorkflows) -> OpenArchive | None:
        """All the service keeps of the owner's one workflow, None when that is nothing,
        or 503. No limit of its own on the call, as for an *unhurried* one."""
        owner, path = workflows.owner_id, f"/v1/workflows/{workflows.workflow_ids[0]}"
        reply = await self._open_archive(workflows, f"{path}/archive")
        if isinstance(reply, OpenArchive):
            return reply
        # A 404 is also what a service without this address says, so ask what it holds.
        if (
            reply.status_code == httpx.codes.NOT_FOUND
            and (await self.read(owner, workflows, path)).get("workflows") == []
        ):
            return None
        raise _unavailable(workflows, _NoAnswer(f"status {reply.status_code}"))

    async def read_artifact(
        self,
        owner: OwnedWorkflows,
        path: str,
        params: dict[str, str | int | list[str]] | None = None,
    ) -> dict[str, Any]:
        """Read an owner's saved artifacts, a manifest or a file preview."""
        try:
            headers = await self._headers(owner.owner_id, owner)
            reply = await self._call("GET", path, headers, params=params)
            _artifact_refusal(reply)
            return _records(reply)
        except _NoAnswer as exc:
            raise _unavailable(owner, exc) from None

    async def artifact_archive(
        self, owner: OwnedWorkflows, path: str, revision: str
    ) -> OpenArchive:
        """Open a pinned download without looking up a workflow."""
        reply = await self._open_archive(owner, path, {"revision": revision})
        if isinstance(reply, OpenArchive):
            return reply
        _artifact_refusal(reply)
        raise _unavailable(owner, _NoAnswer(f"status {reply.status_code}"))

    async def _open_archive(
        self, workflows: OwnedWorkflows, path: str, params: dict[str, str] | None = None
    ) -> OpenArchive | httpx.Response:
        """Hand off the open stream on success and read only refusals into memory."""
        try:
            headers = await self._headers(workflows.owner_id, workflows)
            async with AsyncExitStack() as opened:
                client = await opened.enter_async_context(
                    httpx.AsyncClient(transport=self._transport, timeout=None)
                )
                reply = await opened.enter_async_context(
                    client.stream(
                        "GET", self._url + path, headers=headers, params=params
                    )
                )
                if reply.status_code == httpx.codes.OK:
                    return OpenArchive(reply.aiter_bytes(), opened.pop_all().aclose)
                await reply.aread()
                return reply
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise _unavailable(
                workflows, _NoAnswer(f"the call: {type(exc).__name__}")
            ) from None
        except _NoAnswer as exc:
            raise _unavailable(workflows, exc) from None

    async def _headers(
        self, viewer_id: str, workflows: OwnedWorkflows, *, may_act: bool | None = None
    ) -> dict[str, str]:
        """The new claim, and Google's token where the service sits behind it."""
        if self._private_key is None:
            raise _NoAnswer("GE_API_REFINEMENT_CLAIM_PRIVATE_KEY is not set")
        try:
            key = refinement_claim.private_key(self._private_key.get_secret_value())
        except ValueError:
            raise _NoAnswer(
                "GE_API_REFINEMENT_CLAIM_PRIVATE_KEY is not an Ed25519 PEM key"
            ) from None
        headers = {
            refinement_claim.HEADER: refinement_claim.sign(
                viewer_id, workflows, key, may_act=may_act
            )
        }
        if self._google_token is not None:
            try:
                async with asyncio.timeout(STEP_SECONDS):
                    token = await self._google_token()
            except Exception as exc:  # noqa: BLE001 -- any failure means no token
                raise _NoAnswer(f"Google's token: {type(exc).__name__}") from None
            headers["X-Serverless-Authorization"] = f"Bearer {token}"
        return headers

    async def _call(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        *,
        unhurried: bool = False,
        **sent: Any,
    ) -> httpx.Response:
        """One call to the service, and whatever it answers. An *unhurried* one is
        ended by what stands around it, not by a limit of this app's."""
        # Review note: an unhurried call has no deadline of its own on purpose. The
        # service's Cloud Run request timeout ends it; a new limit needs an incident.
        try:
            # One limit for the whole call: httpx's own starts again at every read.
            async with (
                asyncio.timeout(None if unhurried else STEP_SECONDS),
                httpx.AsyncClient(transport=self._transport, timeout=None) as client,
            ):
                # Read whole and with no limit on its size (Code rule 12): it comes from
                # a private service of the app's own, as what LiteLlmProxyClient reads.
                return await client.request(
                    method, self._url + path, headers=headers, **sent
                )
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            raise _NoAnswer(f"the call: {type(exc).__name__}") from None


def _unavailable(
    workflows: OwnedWorkflows, reason: Exception, told: str = UNAVAILABLE
) -> HTTPException:
    """Log why a call gave nothing, with no address, claim or text of the service."""
    logger.error(
        "refinement service gave no answer owner=%s: %s", workflows.owner_id, reason
    )
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, told)


def _refuse_missing(reply: httpx.Response, missing: str | None) -> None:
    """404 with *missing* for the service's own "not_found", or for a file that is
    gone: another 404 is a service that doesn't fit."""
    # Review note: the word in the body is enough. The service's 404s say "not_found"
    # or "unknown_format", and a workflow outside the claim says the first on purpose.
    if missing and reply.status_code == httpx.codes.NOT_FOUND:
        if "file_gone" in reply.text:
            raise HTTPException(status.HTTP_404_NOT_FOUND, _FILE_GONE)
        if "not_found" in reply.text:
            raise HTTPException(status.HTTP_404_NOT_FOUND, missing)


def _refuse(reply: httpx.Response, missing: str | None, *codes: int) -> None:
    """Pass on a refusal: 404 with *missing*, or one of *codes* with its sentence."""
    _refuse_missing(reply, missing)
    if reply.status_code in codes:
        raise HTTPException(reply.status_code, _sentence(reply))


def _artifact_refusal(reply: httpx.Response) -> None:
    """Keep missing, stale and invalid artifact selectors distinct from outages."""
    _refuse(
        reply,
        NO_SUCH_ARTIFACT,
        httpx.codes.CONFLICT,
        httpx.codes.UNPROCESSABLE_ENTITY,
    )


def _refuse_pack_upload(reply: httpx.Response) -> None:
    """Pass known codes and validated recovery pairs without exposing service text."""
    codes = _PACK_UPLOAD_REFUSALS.get(reply.status_code)
    if not codes:
        return
    said = _refusal_body(reply)
    code = said.get("error")
    if code not in codes:
        return
    if code == "upload_incomplete":
        needed = said.get("needed")
        if isinstance(needed, list):
            raise HTTPException(
                reply.status_code,
                {
                    "error": code,
                    "needed": [
                        {"sha256": row["sha256"], "bytes": row["bytes"]}
                        for row in needed
                        if isinstance(row, dict)
                        and isinstance(row.get("sha256"), str)
                        and _PACK_DIGEST.fullmatch(row["sha256"])
                        and type(row.get("bytes")) is int
                        and row["bytes"] >= 0
                    ],
                },
            )
    raise HTTPException(reply.status_code, code)


def _records(reply: httpx.Response) -> dict[str, Any]:
    """The JSON object a 200 holds, or no answer."""
    if reply.status_code != httpx.codes.OK:
        said = [code for code in _CLAIM_CODES if code in reply.text]
        raise _NoAnswer(" ".join([f"status {reply.status_code}", *said]))
    try:
        # Pydantic writes the answer out again, so its own reader decides: it
        # refuses half a character pair and nesting too deep to write.
        records = from_json(reply.content)
    except ValueError:
        records = None
    if not isinstance(records, dict):
        raise _NoAnswer("status 200 without a JSON object")
    return records


def _logs_records(reply: httpx.Response) -> dict[str, Any]:
    """Require the Logs wire shape and retain fields added by the service."""
    records = _records(reply)
    try:
        checked = _LOGS_DOCUMENT.validate_python(records, strict=True)
    except ValidationError:
        raise _NoAnswer("status 200 with invalid refinement logs") from None
    if checked["format"] != 1:
        raise _NoAnswer("status 200 with unsupported refinement logs format")
    return records


def _sentence(reply: httpx.Response) -> str:
    """A refusal's `summary`, unless it is no sentence a page can show."""
    return _public_sentence(_refusal_body(reply).get("summary"))


def _refusal_body(reply: httpx.Response) -> dict[str, Any]:
    """The service's refusal object when readable."""
    try:
        said = from_json(reply.content)
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}


def _public_sentence(summary: object) -> str:
    """Filter refusal text before showing it on a page."""
    if isinstance(summary, str) and summary and not _NOT_A_SENTENCE.search(summary):
        return summary
    return NOT_ACCEPTED


def _team_refusal(said: dict[str, Any], summary: str) -> str | dict[str, Any]:
    """Project the indexed team refusal, preserving the usual sentence otherwise."""
    problems = said.get("problems")
    if said.get("error") != "team_overrides" or not isinstance(problems, list):
        return summary
    rows = []
    for problem in problems:
        if not isinstance(problem, dict):
            continue
        field, code, row = (problem.get(key) for key in ("field", "code", "row"))
        if (
            isinstance(field, str)
            and _PROBLEM_NAME.fullmatch(field)
            and isinstance(code, str)
            and _PROBLEM_NAME.fullmatch(code)
            and (row is None or (type(row) is int and row >= 0))
        ):
            rows.append(
                {
                    "field": field,
                    "code": code,
                    "row": row,
                    "summary": _public_sentence(problem.get("summary")),
                }
            )
    return {"summary": summary, "problems": rows} if rows else summary
