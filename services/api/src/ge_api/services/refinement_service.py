"""Reads the refinement service answers for one signed-in person (ADR-0086)."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from typing import Any

import httpx
from fastapi import HTTPException, status

from ge_api.services import refinement_claim
from ge_api.services.refinement_claim import OwnedWorkflows
from ge_api.settings import ApiSettings
from ge_cloud_run_identity import CloudRunIdentityTokenProvider

logger = logging.getLogger(__name__)

UNAVAILABLE = "Refinement is unavailable. Try again later."
#: For Google's token, then for the call, as `LiteLlmProxyClient` gives each of its two
#: to the app's other private service.
STEP_SECONDS = 10.0
#: Calls one request has open at a time, as many as a request reads rubrics
#: (`routers/trials.py`) and the app reads documentation images (`routers/docs.py`).
OPEN_CALLS = 4
#: What the service calls a claim it refuses: a wrong key, or a wrong clock.
_CLAIM_CODES = ("claim_refused", "claim_expired")


class _NoAnswer(Exception):
    """Why a call gave nothing to show, in words of this module's own."""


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
        params: dict[str, str | int] | None = None,
    ) -> dict[str, Any]:
        """The records at *path* that *viewer_id* may see of *workflows*, or 503; why
        goes to the log, without the address, the claim or the service's own text."""
        try:
            headers = await self._headers(viewer_id, workflows)
            return await self._get(path, params, headers)
        except _NoAnswer as exc:
            logger.error(
                "refinement service gave no answer owner=%s: %s",
                workflows.owner_id,
                exc,
            )
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE)

    async def read_each(
        self, viewer_id: str, parts: Sequence[OwnedWorkflows], path: str
    ) -> list[dict[str, Any]]:
        """What `read` gives for each of *parts*, in their order. The first that fails
        fails them all: the calls still open are cancelled and no other one starts."""
        waiting = deque(enumerate(parts))
        records: list[dict[str, Any]] = [{} for _ in parts]

        async def read_in_turn() -> None:
            """Read one part after another, until none waits."""
            while waiting:
                place, part = waiting.popleft()
                try:
                    records[place] = await self.read(viewer_id, part, path)
                except BaseException:
                    # Before this reader ends: another could take the next part first.
                    waiting.clear()
                    raise

        try:
            async with asyncio.TaskGroup() as readers:
                for _ in range(OPEN_CALLS):
                    readers.create_task(read_in_turn())
        except ExceptionGroup as failed:
            raise failed.exceptions[0] from None
        return records

    async def _headers(
        self, viewer_id: str, workflows: OwnedWorkflows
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
            refinement_claim.HEADER: refinement_claim.sign(viewer_id, workflows, key)
        }
        if self._google_token is not None:
            try:
                async with asyncio.timeout(STEP_SECONDS):
                    token = await self._google_token()
            except Exception as exc:  # noqa: BLE001 -- any failure means no token
                raise _NoAnswer(f"Google's token: {type(exc).__name__}") from None
            headers["X-Serverless-Authorization"] = f"Bearer {token}"
        return headers

    async def _get(
        self, path: str, params: dict[str, str | int] | None, headers: dict[str, str]
    ) -> dict[str, Any]:
        """The JSON object at *path*; a redirect is an answer like any other refusal."""
        try:
            # One limit for the whole call: httpx's own starts again at every read.
            async with (
                asyncio.timeout(STEP_SECONDS),
                httpx.AsyncClient(transport=self._transport, timeout=None) as client,
            ):
                reply = await client.get(
                    self._url + path, params=params, headers=headers
                )
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            raise _NoAnswer(f"the call: {type(exc).__name__}") from None
        if reply.status_code != httpx.codes.OK:
            said = [code for code in _CLAIM_CODES if code in reply.text]
            raise _NoAnswer(" ".join([f"status {reply.status_code}", *said]))
        try:
            records = reply.json()
        except ValueError:
            records = None
        if not isinstance(records, dict):
            raise _NoAnswer("status 200 without a JSON object")
        return records
