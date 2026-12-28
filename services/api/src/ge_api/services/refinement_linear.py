"""Read a round's pinned Linear issues and post fixed phase reports (ADR-0092)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.refinement_jobs import linear_job
from ge_api.services.refinement_roles import RefinementRefused
from ge_cli_core.scrubber import Scrubber
from ge_core.credentials.live_probe import require_header_safe_secret
from ge_core.gcp_batch.objects import CreateOnlyObjectStore
from ge_core.live_relay import workflow_prefix
from ge_core.models.service_providers import SERVICE_PROVIDERS
from ge_core.ports.secrets import SecretStore

REPORT_PREFIX = "_refinement/linear/"
_REPORTS = {
    "planner": "Automated workflow refinement update: planning started.",
    "builder": "Automated workflow refinement update: build started.",
}
_IDENTIFIER = r"[A-Z][A-Z0-9]*-[1-9][0-9]*"
_URL = re.compile(
    rf"https://linear\.app/([a-z0-9][a-z0-9-]*)/issue/({_IDENTIFIER})(?:/[^/?#\s\\]+)?/?"
)
_IDENTITY = "id identifier url archivedAt trashed"
_RESOLVE = "query Resolve($id: String!) { issue(id: $id) { " + _IDENTITY + " } }"
_READ = (
    """query Read($id: String!, $after: String) {
  issue(id: $id) {
    """
    + _IDENTITY
    + """
    title description state { name }
    comments(after: $after) { nodes { body } pageInfo { hasNextPage endCursor } }
  }
}"""
)
_REPORT = """mutation Report($input: CommentCreateInput!) {
  commentCreate(input: $input) { success comment { id issue { id } } }
}"""


class LinearAsk(BaseModel):
    """A one-based position in the exact list seen by the caller."""

    model_config = ConfigDict(extra="forbid", strict=True)

    operation: Literal["read", "report"]
    slot: int = Field(gt=0)
    targets_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class LinearIssue(BaseModel):
    """The issue fields a job receives, including comment bodies in provider order."""

    identifier: str
    title: str
    state: str
    description: str | None
    comments: list[str]


class LinearReport(BaseModel):
    """Whether this call posted, found a confirmed post or cannot confirm delivery."""

    status: Literal["posted", "duplicate", "unknown"]


@dataclass(frozen=True)
class _Scope:
    """Admission facts that must still match after each external wait."""

    owner: str
    workflow: UUID
    round_id: UUID
    phase: str
    identifier: str
    workspace: str | None
    secret_ref: str = field(repr=False)


def _denied() -> RefinementRefused:
    """Refuse without disclosing the target or provider response."""
    return RefinementRefused("no-access", "Linear access denied")


def _unavailable() -> RefinementRefused:
    """Keep upstream and vault diagnostics inside the app."""
    return RefinementRefused("provider_unavailable", "Linear is unavailable")


async def _scope(
    session: AsyncSession, job_id: UUID, key: str | None, ask: LinearAsk
) -> _Scope:
    """Select a single issue locally, preserving the list's order and duplicates."""
    try:
        row, phase, ref = await linear_job(session, job_id, key)
        targets = row.linear_targets
        if not row.workflow_id or not targets or ask.slot > len(targets):
            raise _denied()
        encoded = json.dumps(
            targets, ensure_ascii=False, separators=(",", ":")
        ).encode()
        if hashlib.sha256(encoded).hexdigest() != ask.targets_sha256:
            raise _denied()
        identifier, workspace = targets[ask.slot - 1], None
        if match := _URL.fullmatch(identifier):
            workspace, identifier = match.groups()
        elif not re.fullmatch(_IDENTIFIER, identifier):
            raise _denied()
        return _Scope(
            row.user_id,
            row.workflow_id,
            row.round_id,
            phase,
            identifier,
            workspace,
            ref,
        )
    finally:
        await session.close()


async def _graphql(
    secret: str, query: str, variables: dict[str, Any]
) -> dict[str, Any]:
    """Send one fixed document without cookies, redirects or upstream error details."""
    try:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                SERVICE_PROVIDERS["linear"].identity_url,
                headers={"Authorization": secret},
                json={"query": query, "variables": variables},
            )
        if response.status_code in (401, 403):
            raise _denied()
        if response.is_success:
            result = response.json()
            if isinstance(result, dict) and result.get("errors", []) == []:
                data = result.get("data")
                if isinstance(data, dict):
                    return data
    except (httpx.HTTPError, ValueError, RecursionError):
        pass
    # The issue query is non-null. Its errors do not reliably distinguish
    # missing issues from provider failures, so keep their details private.
    raise _unavailable()


def _issue_id(scope: _Scope, issue: dict[str, Any]) -> UUID:
    """Reject moved, archived, trashed and mismatched issue results."""
    match = _URL.fullmatch(issue["url"])
    if (
        not match
        or match[2] != scope.identifier
        or issue["identifier"] != scope.identifier
        or (scope.workspace and match[1] != scope.workspace)
        or issue["archivedAt"] is not None
        or issue["trashed"] not in (False, None)
    ):
        raise _denied()
    return UUID(issue["id"])


async def _read(
    scope: _Scope, secret: str, recheck: Callable[[], Awaitable[None]]
) -> LinearIssue:
    """Read every comment page for the same issue and mask the returned text."""
    scrub = Scrubber([secret])
    seen: set[str] = set()
    cursor = None
    issue_id = None
    comments: list[str] = []
    while True:
        await recheck()
        data = await _graphql(
            secret, _READ, {"id": str(issue_id or scope.identifier), "after": cursor}
        )
        issue = data["issue"]
        found = _issue_id(scope, issue)
        if issue_id is not None and issue_id != found:
            raise _denied()
        issue_id = found
        page = issue["comments"]
        comments.extend(scrub(node["body"]) for node in page["nodes"])
        info = page["pageInfo"]
        if info["hasNextPage"] is False:
            break
        cursor = info["endCursor"]
        if (
            info["hasNextPage"] is not True
            or not isinstance(cursor, str)
            or not cursor
            or cursor in seen
        ):
            raise _unavailable()
        seen.add(cursor)
    description = issue["description"]
    return LinearIssue(
        identifier=scrub(scope.identifier),
        title=scrub(issue["title"]),
        state=scrub(issue["state"]["name"]),
        description=None if description is None else scrub(description),
        comments=comments,
    )


async def _report(
    scope: _Scope,
    secret: str,
    store: CreateOnlyObjectStore,
    recheck: Callable[[], Awaitable[None]],
) -> LinearReport:
    """Reserve once across jobs and slots. An uncertain delivery stays reserved."""
    await recheck()
    data = await _graphql(secret, _RESOLVE, {"id": scope.identifier})
    issue_id = _issue_id(scope, data["issue"])
    event = f"{scope.round_id}/{issue_id}/{scope.phase}"
    name = (
        workflow_prefix(scope.owner, scope.workflow)
        + REPORT_PREFIX
        + hashlib.sha256(event.encode()).hexdigest()
    )
    await recheck()
    try:
        if not await store.write_new(name, b"{}"):
            confirmed = await store.exists(name + ".posted")
            return LinearReport(status="duplicate" if confirmed else "unknown")
    except Exception:
        raise _unavailable() from None

    comment_id = str(uuid4())
    fields = {
        "id": comment_id,
        "issueId": str(issue_id),
        "body": _REPORTS[scope.phase],
        "doNotSubscribeToIssue": True,
    }
    try:
        await recheck()
    except (Exception, asyncio.CancelledError):
        # Only the winner can release an unsent report. Once dispatch starts,
        # even a cancellation can leave a comment on the issue.
        with suppress(Exception):
            await store.delete_prefix(name)
        raise
    try:
        result = (await _graphql(secret, _REPORT, {"input": fields}))["commentCreate"]
        comment = result["comment"]
        if (
            result["success"] is True
            and comment["id"] == comment_id
            and comment["issue"]["id"] == str(issue_id)
        ):
            await store.write_new(name + ".posted", b"{}")
            return LinearReport(status="posted")
    except RefinementRefused as exc:
        if exc.code == "no-access":
            raise
    except Exception:
        pass
    return LinearReport(status="unknown")


async def job_linear(
    session: AsyncSession,
    vault: SecretStore,
    store: CreateOnlyObjectStore,
    job_id: UUID,
    key: str | None,
    ask: LinearAsk,
) -> LinearIssue | LinearReport:
    """Recheck access before releasing results and keep the key in the app."""
    scope = await _scope(session, job_id, key, ask)

    async def recheck() -> None:
        """Read fresh rows before dispatch and after the final external call."""
        if await _scope(session, job_id, key, ask) != scope:
            raise _denied()

    try:
        secret = await vault.get(scope.secret_ref)
        if not secret:
            raise _unavailable()
        require_header_safe_secret(secret)
    except Exception:
        raise _unavailable() from None
    try:
        result = (
            await _read(scope, secret, recheck)
            if ask.operation == "read"
            else await _report(scope, secret, store, recheck)
        )
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
        raise _unavailable() from None
    await recheck()
    return result
