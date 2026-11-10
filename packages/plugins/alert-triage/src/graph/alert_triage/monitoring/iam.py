"""Thin Cloud Resource Manager reader for one project's IAM policy, built against a recorded live response."""

from collections.abc import Callable
from typing import Any

import httpx

DEFAULT_BASE_URL = "https://cloudresourcemanager.googleapis.com"


class IamError(RuntimeError):
    """Resource Manager refused the read; the message is the API's own."""


class IamClient:
    """Read the live IAM policy of one project with the reader account's token."""

    def __init__(
        self,
        project: str,
        *,
        token: Callable[[], str],
        base_url: str = DEFAULT_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """Bind the project, a bearer-token source and the API host."""
        self._project = project
        self._token = token
        self._http = httpx.Client(base_url=base_url, transport=transport, timeout=30.0)

    def close(self) -> None:
        """Release the HTTP connection pool."""
        self._http.close()

    def bindings(self) -> list[dict[str, Any]]:
        """Every binding of the project's policy, conditions included (policy version 3)."""
        response = self._http.post(
            f"/v3/projects/{self._project}:getIamPolicy",
            json={"options": {"requestedPolicyVersion": 3}},
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        body = response.json()
        if response.is_error:
            raise IamError(body.get("error", {}).get("message", response.text))
        return list(body.get("bindings", []))
