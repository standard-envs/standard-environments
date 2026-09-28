"""Secret material port -- where the plaintext actually lives.

`user_credentials.secret_ref` holds a *reference*, never a secret. That single
column type is the difference between a database dump being an inconvenience
and being an incident, and it is why this port exists rather than a `secret`
column with an application-level encrypt/decrypt helper: an encryption helper
puts the key in the same process as the ciphertext, which is a longer sentence
for "plaintext".

    LocalFileSecretStore  -> mode-0600 files under `.ge-data/secrets`  (POC)
    KmsSecretStore        -> Secret Manager / KMS resource name        (cloud)

Ordinary credentials use random references. Durable allocations reserve and
atomically fill opaque scoped references before persisting their identity.

**The honest security property, stated once.** SPEC 8.4j says "the platform
never handles the credential in plaintext outside the container", and that is
not achievable as written: our API receives the secret on registration and our
worker composes the child environment, so plaintext passes through platform
memory at least twice. What this port delivers is the achievable property --
**never persisted in plaintext by us, and never returned over the API**. The
ticket records the spec amendment rather than quietly reinterpreting the
sentence.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

__all__ = [
    "EnumerableSecretStore",
    "ReservedSecretStore",
    "SecretNotFound",
    "SecretStore",
]


class SecretNotFound(KeyError):
    """No secret behind this reference.

    A distinct type because the two ways it happens want different handling: a
    reference the store never issued is a bug, and a reference whose material
    was deleted out from under a live row is an operational failure that must
    fail the run rather than silently produce an empty credential. Both are
    refusals; neither is an empty string.
    """

    def __init__(self, ref: str) -> None:
        self.ref = ref
        super().__init__(f"no secret material for reference {ref!r}")


@runtime_checkable
class SecretStore(Protocol):
    """Stores and resolves secret material by opaque reference.

    Implementations must treat the reference as opaque to callers and must
    never embed the secret in it -- a reference is stored in Postgres, logged
    in a trace, and printed in an error message, which are exactly the three
    places the secret must not be.
    """

    async def put(self, secret: str) -> str:
        """Store *secret* and return the reference that resolves it."""
        ...

    async def get(self, ref: str) -> str:
        """Resolve *ref*, or raise `SecretNotFound`."""
        ...

    async def delete(self, ref: str) -> None:
        """Destroy the material behind *ref*. Idempotent.

        Called when a credential is revoked. The *row* survives revocation so
        `cost_attribution` can still name the provider and kind of a past
        trial's credential; the material does not, because a revoked token that
        is still readable is a revocation nobody performed.
        """
        ...


@runtime_checkable
class ReservedSecretStore(SecretStore, Protocol):
    """Gateway-only capability for a durable allocation reserved before mint."""

    def reference_for(self, scope: str) -> str:
        """Return the stable opaque reference reserved for *scope*."""
        ...

    async def put_at(self, ref: str, secret: str) -> None:
        """Atomically fill a reference reserved for the same allocation."""
        ...


@runtime_checkable
class EnumerableSecretStore(ReservedSecretStore, Protocol):
    """A store that can list its material, for the orphan sweep and migrations."""

    def iter_refs(self) -> AsyncIterator[str]:
        """Every reference with material behind it."""
        ...
