"""WorkOS invitations for People: send, list pending, resend and revoke.

Shapes follow the Staging responses recorded in tests/fixtures/workos_invitations."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_API = "https://api.workos.com/user_management/invitations"
_MAX_BODY = 1_000_000
_MAX_PAGES = 10
_ID_PATTERN = r"^invitation_[A-Za-z0-9]+$"


class Invitation(BaseModel):
    """The fields People shows. The invite token and accept URL are never kept."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str = Field(pattern=_ID_PATTERN, max_length=256)
    email: str
    state: Literal["pending", "accepted", "expired", "revoked"]
    expires_at: datetime
    created_at: datetime


class InvitationRefused(Exception):
    """WorkOS refused the request; the message is WorkOS's own, safe to show."""


class InvitationsUnavailable(Exception):
    """WorkOS could not be reached or did not accept GE's key."""


class WorkOSInvitations:
    def __init__(
        self, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        if not api_key:
            raise ValueError("WorkOS API key is required")
        self._api_key = api_key
        self._transport = transport

    async def send(self, email: str) -> Invitation:
        return _invitation(await self._request("POST", _API, json={"email": email}))

    async def pending(self) -> list[Invitation]:
        """Every pending invitation, following WorkOS's `after` cursor page by page."""
        pending: list[Invitation] = []
        params = {"limit": "100"}
        for _ in range(_MAX_PAGES):
            document = await self._request("GET", _API, params=params)
            rows = document.get("data")
            if not isinstance(rows, list):
                raise InvitationsUnavailable(
                    "WorkOS returned an unreadable invitation list"
                )
            pending.extend(
                each for each in map(_invitation, rows) if each.state == "pending"
            )
            metadata = document.get("list_metadata")
            after = metadata.get("after") if isinstance(metadata, dict) else None
            if not isinstance(after, str) or not after:
                return pending
            params = {"limit": "100", "after": after}
        raise InvitationsUnavailable("WorkOS invitation list exceeds the page limit")

    async def resend(self, invitation_id: str) -> Invitation:
        return _invitation(
            await self._request("POST", f"{_API}/{_path_id(invitation_id)}/resend")
        )

    async def revoke(self, invitation_id: str) -> Invitation:
        return _invitation(
            await self._request("POST", f"{_API}/{_path_id(invitation_id)}/revoke")
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            async with (
                httpx.AsyncClient(
                    transport=self._transport, timeout=10, follow_redirects=False
                ) as client,
                client.stream(
                    method,
                    url,
                    json=json,
                    params=params,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                ) as response,
            ):
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > _MAX_BODY:
                        raise InvitationsUnavailable(
                            "WorkOS response exceeds size limit"
                        )
        except httpx.HTTPError as exc:
            raise InvitationsUnavailable("WorkOS did not answer") from exc
        document = _json_object(bytes(body))
        if response.status_code in (401, 403):
            raise InvitationsUnavailable("WorkOS did not accept GE's API key")
        if response.status_code >= 500 or response.status_code in (301, 302, 307, 308):
            raise InvitationsUnavailable(f"WorkOS answered HTTP {response.status_code}")
        if response.status_code >= 400:
            raise InvitationRefused(_refusal(document, response.status_code))
        return document


def _invitation(document: object) -> Invitation:
    try:
        return Invitation.model_validate(document)
    except ValidationError as exc:
        raise InvitationsUnavailable(
            "WorkOS returned an unreadable invitation"
        ) from exc


def _path_id(invitation_id: str) -> str:
    if len(invitation_id) > 256 or not re.fullmatch(_ID_PATTERN, invitation_id):
        raise InvitationRefused("not a WorkOS invitation id")
    return invitation_id


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        document = json.loads(body) if body else {}
    except ValueError:
        document = {}
    return document if isinstance(document, dict) else {}


def _refusal(document: dict[str, Any], status: int) -> str:
    errors = document.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        message = errors[0].get("message")
        if isinstance(message, str) and message:
            return message
    message = document.get("message")
    return (
        message
        if isinstance(message, str) and message
        else f"WorkOS refused (HTTP {status})"
    )
