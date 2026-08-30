"""LiteLLM proxy control-plane adapter and harness runtime channels."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, SecretStr


class LiteLlmProxyError(RuntimeError):
    """A sanitized proxy transport or HTTP failure."""


class LiteLlmProxyContractError(LiteLlmProxyError):
    """The proxy answered successfully with an unusable payload."""


class VirtualKeyRequest(BaseModel):
    job_id: UUID
    trial_id: UUID
    user_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    max_budget_usd: float = Field(gt=0, allow_inf_nan=False)
    duration: str = Field(default="24h", min_length=1)


class VirtualKeyGrant(BaseModel):
    secret: SecretStr
    token_id: str = Field(min_length=1)
    key_alias: str = Field(min_length=1)
    max_budget_usd: float = Field(gt=0, allow_inf_nan=False)


class LiteLlmProxyClient:
    def __init__(
        self,
        *,
        base_url: str,
        master_key: str,
        http: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._master_key = master_key
        self._http = http
        self._timeout = timeout_seconds

    async def is_ready(self) -> bool:
        try:
            response = await self._request("GET", "/health/readiness")
        except LiteLlmProxyError:
            return False
        return response.status_code == 200

    async def mint_virtual_key(self, request: VirtualKeyRequest) -> VirtualKeyGrant:
        alias = f"ge-job-{request.job_id}-trial-{request.trial_id}"
        payload = {
            "key_alias": alias,
            "duration": request.duration,
            "models": [request.model],
            "max_budget": request.max_budget_usd,
            "metadata": {
                "job_id": str(request.job_id),
                "trial_id": str(request.trial_id),
                "user_id": request.user_id,
            },
            "key_type": "llm_api",
        }
        response = await self._request("POST", "/key/generate", json=payload)
        data = self._json_object(response, endpoint="/key/generate")
        secret = data.get("key") or data.get("token")
        token_id = data.get("token_id")
        if not isinstance(secret, str) or not secret:
            raise LiteLlmProxyContractError(
                "LiteLLM /key/generate returned no recoverable key"
            )
        if not isinstance(token_id, str) or not token_id:
            raise LiteLlmProxyContractError(
                "LiteLLM /key/generate returned no token identifier"
            )
        return VirtualKeyGrant(
            secret=SecretStr(secret),
            token_id=token_id,
            key_alias=alias,
            max_budget_usd=request.max_budget_usd,
        )

    async def revoke_virtual_key(self, key: str) -> None:
        await self._request(
            "POST", "/key/delete", json={"keys": [key]}, accept_not_found=True
        )

    def runtime_env(self, key: str) -> dict[str, str]:
        return {
            "ANTHROPIC_API_KEY": key,
            "ANTHROPIC_BASE_URL": self._base_url,
            "LITELLM_KEY": key,
            "OPENAI_API_KEY": key,
            "OPENAI_BASE_URL": f"{self._base_url}/v1",
        }

    async def _request(
        self,
        method: str,
        endpoint: str,
        *,
        json: Mapping[str, Any] | None = None,
        accept_not_found: bool = False,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._master_key}"}
        try:
            if self._http is not None:
                response = await self._http.request(
                    method,
                    f"{self._base_url}{endpoint}",
                    headers=headers,
                    json=json,
                    timeout=self._timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.request(
                        method,
                        f"{self._base_url}{endpoint}",
                        headers=headers,
                        json=json,
                    )
            if not (accept_not_found and response.status_code == 404):
                response.raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            suffix = (
                f" returned HTTP {status}" if status is not None else " was unreachable"
            )
            raise LiteLlmProxyError(f"LiteLLM {endpoint}{suffix}") from None
        return response

    @staticmethod
    def _json_object(response: httpx.Response, *, endpoint: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            raise LiteLlmProxyContractError(
                f"LiteLLM {endpoint} returned invalid JSON"
            ) from None
        if not isinstance(payload, dict):
            raise LiteLlmProxyContractError(
                f"LiteLLM {endpoint} returned a non-object payload"
            )
        return payload
