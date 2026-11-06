"""API-key auth in front of any `IdentityProvider` (SPEC 402); a prefixed
bearer is a presented key and a bad one fails closed, never falls through."""

from __future__ import annotations

from collections.abc import Mapping

from ge_core.ports.identity import ApiKeyAuthenticator, IdentityProvider, Principal


class ApiKeyIdentity:
    """Authenticate API keys before the configured identity provider."""

    def __init__(
        self,
        delegate: IdentityProvider,
        keys: ApiKeyAuthenticator,
        key_prefix: str,
    ) -> None:
        """Keep the key authenticator and delegated identity provider."""
        self._delegate = delegate
        self._keys = keys
        self._key_prefix = key_prefix

    async def authenticate(self, headers: Mapping[str, str]) -> Principal | None:
        """Authenticate an ordinary request, with no fallback for presented keys."""
        return await self._authenticate(headers, stream=False)

    async def authenticate_for_stream(
        self, headers: Mapping[str, str]
    ) -> Principal | None:
        """Preserve transient failures when reauthenticating an existing stream."""
        return await self._authenticate(headers, stream=True)

    async def _authenticate(
        self, headers: Mapping[str, str], *, stream: bool
    ) -> Principal | None:
        """Route a key to its verifier or delegate the same credentials."""
        lowered = {name.lower(): value for name, value in headers.items()}
        bearer = lowered.get("authorization", "")
        if bearer.lower().startswith("bearer "):
            token = bearer[len("bearer ") :].strip()
            if self._key_prefix and token.startswith(self._key_prefix):
                return await self._keys.authenticate(token)
        authenticate = (
            getattr(
                self._delegate, "authenticate_for_stream", self._delegate.authenticate
            )
            if stream
            else self._delegate.authenticate
        )
        return await authenticate(headers)

    async def principal_for(self, user_id: str) -> Principal | None:
        """Look up the account without a presented credential."""
        return await self._delegate.principal_for(user_id)
