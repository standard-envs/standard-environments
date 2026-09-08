"""API-key auth in front of any `IdentityProvider` (SPEC 402); a prefixed
bearer is a presented key and a bad one fails closed, never falls through."""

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
            if self._key_prefix and token.startswith(self._key_prefix):
                return await self._keys.authenticate(token)
        return await self._delegate.authenticate(headers)

    async def principal_for(self, user_id: str) -> Principal | None:
        return await self._delegate.principal_for(user_id)
