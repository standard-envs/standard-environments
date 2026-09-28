"""A KMS that answers in the response shapes recorded live on 2026-09-28
(`packages/ge-core/tests/fixtures/kms-encrypt-decrypt-2026-09-28.json`)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import google_crc32c

from ge_core.adapters.kms_secrets import KmsSecretStore
from ge_core.gcp_batch.objects import LocalNamedObjectStore

_FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "packages/ge-core/tests/fixtures/kms-encrypt-decrypt-2026-09-28.json"
    ).read_text()
)
KEY = "projects/p/locations/us-east1/keyRings/ge-dev/cryptoKeys/ge-dev-vault"


def _crc(data: bytes) -> str:
    return str(google_crc32c.value(data))


class _Response:
    def __init__(self, status: int, body: dict) -> None:
        self.status_code = status
        self._body = body

    def json(self) -> dict:
        return self._body


class FakeKms:
    def __init__(self) -> None:
        self._sealed: dict[str, tuple[bytes, str]] = {}

    def close(self) -> None:
        return None

    def post(self, url: str, *, json: dict[str, Any], timeout: float) -> _Response:
        if url.endswith(":encrypt"):
            # Cloud KMS Encrypt refuses plaintext over 64 KiB.
            if len(base64.b64decode(json["plaintext"])) > 65536:
                return _Response(
                    400,
                    {
                        "error": {
                            "code": 400,
                            "status": "INVALID_ARGUMENT",
                            "message": "Plaintext exceeds the 65536-byte limit",
                        }
                    },
                )
            raw = f"ct-{len(self._sealed)}".encode()
            token = base64.b64encode(raw).decode()
            self._sealed[token] = (
                base64.b64decode(json["plaintext"]),
                json["additionalAuthenticatedData"],
            )
            return _Response(
                200,
                {
                    **_FIXTURE["encrypt_with_crc"]["body"],
                    "ciphertext": token,
                    "ciphertextCrc32c": _crc(raw),
                },
            )
        plaintext, aad = self._sealed.get(json["ciphertext"], (b"", ""))
        if aad != json["additionalAuthenticatedData"]:
            return _Response(400, _FIXTURE["decrypt_wrong_aad"]["body"])
        body = {**_FIXTURE["decrypt_with_crc"]["body"]}
        body["plaintext"] = base64.b64encode(plaintext).decode()
        body["plaintextCrc32c"] = _crc(plaintext)
        return _Response(200, body)


def kms_store(root: Path) -> KmsSecretStore:
    return KmsSecretStore(
        key=KEY, objects=LocalNamedObjectStore(root), session=FakeKms()
    )
