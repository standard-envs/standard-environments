"""Layers durable API-key auth in front of any `IdentityProvider` (SPEC 402).

A bearer token carrying the configured key prefix is a presented API key, not
a token for the wrapped provider -- so a wrong or expired key is a failure,
never a fallthrough to `delegate` (the same rule `dev_identity.py` applies).
"""

from __future__ import annotations

from collections.abc import Mapping

from ge_core.ports.identity import ApiKeyAuthenticator, IdentityProvider, Principal


class ApiKeyIdentity:
    def __init__(
        self,
        delegate: IdentityProvider,
        keys: ApiKeyAuthenticator,
        key_prefix: str,
    ) -> None:
        self._delegate = delegate
        self._keys = keys
        self._key_prefix = key_prefix

    async def authenticate(self, headers: Mapping[str, str]) -> Principal | None:
        lowered = {name.lower(): value for name, value in headers.items()}
        bearer = lowered.get("authorization", "")
        if bearer.lower().startswith("bearer "):
            token = bearer[len("bearer ") :].strip()
            if token.startswith(self._key_prefix):
                return await self._keys.authenticate(token)
        return await self._delegate.authenticate(headers)

    async def principal_for(self, user_id: str) -> Principal | None:
        return await self._delegate.principal_for(user_id)
