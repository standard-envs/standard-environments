"""Cloud secret store: one object per secret, sealed locally under a data key that KMS
wraps; both layers bind the reference, so a copy under another name never opens."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets as _secrets
from collections.abc import AsyncIterator
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ge_core.gcp_batch.objects import NamedObjectMissing, NamedObjectStore
from ge_core.ports.secrets import SecretNotFound

__all__ = ["KmsSecretStore"]

#: `kms:<32 hex>`; the hex matches the file store's, so a migration keeps it.
_REF_PATTERN = re.compile(r"^kms:[0-9a-f]{32}$")
_PREFIX = "secrets/"
_KMS = "https://cloudkms.googleapis.com/v1"
_TIMEOUT_SECONDS = 30.0


class KmsSecretStore:
    """`SecretStore` backed by Cloud KMS and a named-object bucket."""

    #: `session` is a `google.auth.transport.requests.AuthorizedSession` in
    #: production; only its `post(url, json=, timeout=)` is used.
    def __init__(self, *, key: str, objects: NamedObjectStore, session: Any) -> None:
        self._key = key
        self._objects = objects
        self._session = session

    @staticmethod
    def _hex(ref: str) -> str:
        if not _REF_PATTERN.match(ref):
            raise SecretNotFound(ref)
        return ref.removeprefix("kms:")

    def _call(self, verb: str, body: dict[str, str]) -> dict[str, Any]:
        response = self._session.post(
            f"{_KMS}/{self._key}:{verb}", json=body, timeout=_TIMEOUT_SECONDS
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code == 200 and isinstance(payload, dict):
            return payload
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        message = f"KMS {verb} on {self._key}: {error.get('message', 'no detail')}"
        if response.status_code == 403:
            raise PermissionError(message)
        # Only a refused authentication tag means "not this reference's ciphertext";
        # a malformed request, a disabled key version or an outage must fail closed.
        if (
            verb == "decrypt"
            and error.get("status") == "INVALID_ARGUMENT"
            and str(error.get("message", "")).startswith("Decryption failed")
        ):
            raise ValueError(message)
        raise RuntimeError(message)

    # -- put -------------------------------------------------------------

    def reference_for(self, scope: str) -> str:
        if not scope:
            raise ValueError("secret scope must be nonempty")
        return f"kms:{hashlib.blake2b(scope.encode(), digest_size=16).hexdigest()}"

    async def put_at(self, ref: str, secret: str) -> None:
        hexname = self._hex(ref)
        # KMS encrypts at most 64 KiB; a redaction capture may be 1 MiB, so KMS
        # wraps only the data key and the payload is sealed here.
        data_key = AESGCM.generate_key(bit_length=256)
        nonce = _secrets.token_bytes(12)
        body = AESGCM(data_key).encrypt(nonce, secret.encode(), ref.encode())
        wrapped = await asyncio.to_thread(
            self._call,
            "encrypt",
            {
                "plaintext": base64.b64encode(data_key).decode(),
                "additionalAuthenticatedData": base64.b64encode(ref.encode()).decode(),
            },
        )
        envelope = {
            "key_version": wrapped["name"],
            "wrapped_key": wrapped["ciphertext"],
            "nonce": base64.b64encode(nonce).decode(),
            "ciphertext": base64.b64encode(body).decode(),
        }
        await self._objects.write(_PREFIX + hexname, json.dumps(envelope).encode())

    async def put(self, secret: str) -> str:
        ref = f"kms:{_secrets.token_hex(16)}"
        await self.put_at(ref, secret)
        return ref

    # -- get / delete -----------------------------------------------------

    async def get(self, ref: str) -> str:
        hexname = self._hex(ref)
        try:
            envelope = json.loads(await self._objects.read(_PREFIX + hexname))
        except NamedObjectMissing:
            raise SecretNotFound(ref) from None
        try:
            opened = await asyncio.to_thread(
                self._call,
                "decrypt",
                {
                    "ciphertext": envelope["wrapped_key"],
                    "additionalAuthenticatedData": base64.b64encode(
                        ref.encode()
                    ).decode(),
                },
            )
        except ValueError:
            # A data key wrapped for another reference's name: refused, never returned.
            raise SecretNotFound(ref) from None
        try:
            plaintext = AESGCM(base64.b64decode(opened["plaintext"])).decrypt(
                base64.b64decode(envelope["nonce"]),
                base64.b64decode(envelope["ciphertext"]),
                ref.encode(),
            )
        except InvalidTag:
            # The key opened but the body did not: tampering, which must fail closed.
            raise RuntimeError(
                f"vault object for {ref} failed authentication"
            ) from None
        return plaintext.decode()

    async def delete(self, ref: str) -> None:
        # A prefix delete is exact here: `put_at` only writes `secrets/<32 hex>`,
        # fixed width, so no vault object's name can extend another's.
        await self._objects.delete_prefix(_PREFIX + self._hex(ref))

    async def close(self) -> None:
        """Release the bucket client and the KMS HTTP session."""
        close_objects = getattr(self._objects, "close", None)
        if close_objects is not None:
            await close_objects()
        await asyncio.to_thread(self._session.close)

    async def iter_refs(self) -> AsyncIterator[str]:
        """Every reference with material behind it, for the orphan sweep."""
        async for name in self._objects.names(_PREFIX):
            yield "kms:" + name.removeprefix(_PREFIX)
