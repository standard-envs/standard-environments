"""The cloud vault: one enveloped object per secret, its reference bound as AAD;
KMS responses are the shapes recorded live against `ge-dev-vault` on 2026-09-28."""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any

import google_crc32c
import pytest

from ge_core.adapters.kms_secrets import KmsSecretStore
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.gcp_batch.objects import LocalNamedObjectStore
from ge_core.ports.secrets import SecretNotFound

FIXTURE = json.loads(
    (
        Path(__file__).parent / "fixtures" / "kms-encrypt-decrypt-2026-09-28.json"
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
    """A KMS that keeps plaintext by (ciphertext, aad), answering in the recorded
    response shapes; a decrypt under other additional data fails as KMS does."""

    def __init__(self, *, deny: bool = False) -> None:
        self.requests: list[tuple[str, dict]] = []
        self._sealed: dict[str, tuple[bytes, str]] = {}
        self._deny = deny
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def post(self, url: str, json: dict[str, Any], timeout: float) -> _Response:
        self.requests.append((url, json))
        if self._deny:
            return _Response(
                403,
                {
                    "error": {
                        "code": 403,
                        "status": "PERMISSION_DENIED",
                        "message": "Permission "
                        "'cloudkms.cryptoKeyVersions.useToEncrypt' denied",
                    }
                },
            )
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
            body = dict(FIXTURE["encrypt_with_crc"]["body"])
            raw = f"ct-{len(self._sealed)}".encode()
            token = base64.b64encode(raw).decode()
            body["ciphertext"] = token
            body["ciphertextCrc32c"] = _crc(raw)
            body["verifiedPlaintextCrc32c"] = json.get("plaintextCrc32c") == _crc(
                base64.b64decode(json["plaintext"])
            )
            body["verifiedAdditionalAuthenticatedDataCrc32c"] = json.get(
                "additionalAuthenticatedDataCrc32c"
            ) == _crc(base64.b64decode(json["additionalAuthenticatedData"]))
            self._sealed[token] = (
                base64.b64decode(json["plaintext"]),
                json["additionalAuthenticatedData"],
            )
            return _Response(200, body)
        plaintext, aad = self._sealed.get(json["ciphertext"], (b"", ""))
        if aad != json["additionalAuthenticatedData"]:
            return _Response(400, FIXTURE["decrypt_wrong_aad"]["body"])
        body = dict(FIXTURE["decrypt_with_crc"]["body"])
        body["plaintext"] = base64.b64encode(plaintext).decode()
        body["plaintextCrc32c"] = _crc(plaintext)
        return _Response(200, body)


def _store(
    tmp_path: Path, kms: FakeKms
) -> tuple[KmsSecretStore, LocalNamedObjectStore]:
    objects = LocalNamedObjectStore(tmp_path / "vault")
    return KmsSecretStore(key=KEY, objects=objects, session=kms), objects


async def test_put_then_get_returns_the_secret_and_stores_only_ciphertext(
    tmp_path: Path,
) -> None:
    kms = FakeKms()
    store, objects = _store(tmp_path, kms)

    ref = await store.put("sk-live-secret")

    assert ref.startswith("kms:") and len(ref) == 36
    assert await store.get(ref) == "sk-live-secret"
    stored = await objects.read(f"secrets/{ref.removeprefix('kms:')}")
    assert b"sk-live-secret" not in stored
    url, body = kms.requests[0]
    assert url == f"https://cloudkms.googleapis.com/v1/{KEY}:encrypt"
    assert base64.b64decode(body["additionalAuthenticatedData"]).decode() == ref


async def test_an_empty_password_round_trips_through_the_vault(tmp_path: Path) -> None:
    """A passwordless database still has a stored value distinct from a missing one."""
    store, _ = _store(tmp_path, FakeKms())

    ref = await store.put("")

    assert await store.get(ref) == ""
    await store.delete(ref)
    with pytest.raises(SecretNotFound):
        await store.get(ref)


async def test_a_scoped_reference_keeps_the_file_stores_hex(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, FakeKms())
    local = LocalFileSecretStore(tmp_path / "files")

    ref = store.reference_for("route:job-1")

    assert ref == "kms:" + local.reference_for("route:job-1").removeprefix("file:")
    await store.put_at(ref, "scoped")
    assert await store.get(ref) == "scoped"


@pytest.mark.parametrize("ref", ["file:" + "a" * 32, "../x", "kms:short"])
async def test_a_reference_this_store_did_not_issue_is_refused_offline(
    tmp_path: Path, ref: str
) -> None:
    kms = FakeKms()
    store, _ = _store(tmp_path, kms)

    with pytest.raises(SecretNotFound):
        await store.get(ref)
    assert kms.requests == []


async def test_ciphertext_moved_to_another_name_does_not_decrypt(
    tmp_path: Path,
) -> None:
    store, objects = _store(tmp_path, FakeKms())
    ref = await store.put("secret")
    other = "kms:" + "f" * 32
    await objects.write(
        f"secrets/{'f' * 32}", await objects.read(f"secrets/{ref.removeprefix('kms:')}")
    )

    # Fails closed: a masking path must never read a live secret as absent.
    with pytest.raises(RuntimeError):
        await store.get(other)


async def test_a_denied_key_names_the_key_and_the_permission(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, FakeKms(deny=True))

    with pytest.raises(PermissionError, match="ge-dev-vault.*useToEncrypt"):
        await store.put("secret")


async def test_deleting_a_missing_reference_is_a_no_op(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, FakeKms())

    await store.delete("kms:" + "0" * 32)


async def test_a_deleted_secrets_reference_is_not_issued_again(tmp_path: Path) -> None:
    """The cleanup deletes with no lock held, so a later put must not reuse the ref."""
    store, _ = _store(tmp_path, FakeKms())
    deleted = await store.put("one")
    await store.delete(deleted)

    assert await store.put("one") != deleted


async def test_every_stored_reference_is_listed(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, FakeKms())
    first = await store.put("one")
    second = await store.put("two")

    assert sorted([ref async for ref in store.iter_refs()]) == sorted([first, second])


def test_the_kms_backend_requires_its_key_and_bucket() -> None:
    from pydantic import ValidationError

    from ge_core.config import SecretsSettings

    with pytest.raises(ValidationError, match="vault_bucket"):
        SecretsSettings.model_validate({"backend": "kms", "kms_key": KEY})


def test_a_malformed_kms_key_is_refused_at_settings_time() -> None:
    """Not an IndexError later, deep inside the factory."""
    from pydantic import ValidationError

    from ge_core.config import SecretsSettings

    with pytest.raises(ValidationError, match="cryptoKeys"):
        SecretsSettings.model_validate(
            {"backend": "kms", "kms_key": "ge-dev-vault", "vault_bucket": "b"}
        )


class _NotJson(_Response):
    def json(self) -> dict:
        raise ValueError("Expecting value: line 1 column 1 (char 0)")


class _FailingDecrypt(FakeKms):
    def __init__(self, response: _Response) -> None:
        super().__init__()
        self._response = response

    def post(self, url: str, json: dict[str, Any], timeout: float) -> _Response:
        if url.endswith(":decrypt"):
            return self._response
        return super().post(url, json, timeout)


@pytest.mark.parametrize(
    "response",
    [
        _Response(
            400,
            {
                "error": {
                    "code": 400,
                    "status": "FAILED_PRECONDITION",
                    "message": "The request cannot be fulfilled: key version disabled",
                }
            },
        ),
        _NotJson(503, {}),
        _Response(
            400,
            {
                "error": {
                    "code": 400,
                    "status": "INVALID_ARGUMENT",
                    "message": "Invalid value at 'ciphertext' (TYPE_BYTES)",
                }
            },
        ),
    ],
    ids=["disabled-key-version", "non-json-outage", "malformed-request"],
)
async def test_a_kms_fault_is_an_error_never_a_missing_secret(
    tmp_path: Path, response: _Response
) -> None:
    """A missing secret drops out of the ingest mask set; a fault must not."""
    store, _ = _store(tmp_path, _FailingDecrypt(response))
    ref = await store.put("sk-live-secret")

    with pytest.raises(RuntimeError):
        await store.get(ref)


async def test_a_deleted_secret_is_gone_from_the_bucket(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, FakeKms())
    ref = await store.put("sk-live-secret")

    await store.delete(ref)

    with pytest.raises(SecretNotFound):
        await store.get(ref)
    assert [r async for r in store.iter_refs()] == []


async def test_close_releases_the_bucket_client_and_the_kms_session(
    tmp_path: Path,
) -> None:
    class ClosingObjects(LocalNamedObjectStore):
        closed = False

        async def close(self) -> None:
            self.closed = True

    kms = FakeKms()
    objects = ClosingObjects(tmp_path / "vault")
    store = KmsSecretStore(key=KEY, objects=objects, session=kms)

    await store.close()

    assert kms.closed and objects.closed


async def test_a_secret_over_the_kms_limit_round_trips_and_kms_sees_only_a_key(
    tmp_path: Path,
) -> None:
    """A redaction capture may be 1 MiB; KMS Encrypt takes at most 64 KiB."""
    kms = FakeKms()
    store, objects = _store(tmp_path, kms)
    capture = "m" * (90 * 1024)

    ref = await store.put(capture)

    assert await store.get(ref) == capture
    encrypt = next(body for url, body in kms.requests if url.endswith(":encrypt"))
    assert len(base64.b64decode(encrypt["plaintext"])) == 32
    assert capture.encode() not in await objects.read(f"secrets/{ref[4:]}")


async def test_a_tampered_body_is_an_error_never_a_missing_secret(
    tmp_path: Path,
) -> None:
    store, objects = _store(tmp_path, FakeKms())
    ref = await store.put("sk-live-secret")
    name = f"secrets/{ref[4:]}"
    envelope = json.loads(await objects.read(name))
    body = bytearray(base64.b64decode(envelope["ciphertext"]))
    body[0] ^= 1
    envelope["ciphertext"] = base64.b64encode(bytes(body)).decode()
    await objects.write(name, json.dumps(envelope).encode())

    with pytest.raises(RuntimeError, match="authentication"):
        await store.get(ref)


class _CorruptingKms(FakeKms):
    """Answers 200 but with bytes that do not match their CRC32C."""

    def __init__(self, verb: str) -> None:
        super().__init__()
        self._verb = verb

    def post(self, url: str, json: dict[str, Any], timeout: float) -> _Response:
        response = super().post(url, json, timeout)
        if url.endswith(f":{self._verb}") and response.status_code == 200:
            body = dict(response._body)
            field = "ciphertextCrc32c" if self._verb == "encrypt" else "plaintextCrc32c"
            body[field] = str(int(body[field]) ^ 1)
            return _Response(200, body)
        return response


async def test_a_corrupted_encrypt_response_is_never_stored(tmp_path: Path) -> None:
    store, objects = _store(tmp_path, _CorruptingKms("encrypt"))

    with pytest.raises(RuntimeError, match="CRC32C"):
        await store.put("sk-live-secret")

    assert [name async for name in objects.names("secrets/")] == []


async def test_a_corrupted_decrypt_response_is_an_error(tmp_path: Path) -> None:
    kms = _CorruptingKms("decrypt")
    store, _ = _store(tmp_path, kms)
    ref = await store.put("sk-live-secret")

    with pytest.raises(RuntimeError, match="CRC32C"):
        await store.get(ref)


class _ThreadNoting(FakeKms):
    """A KMS that notes the thread each call ran on."""

    def __init__(self) -> None:
        """Start with no calls noted."""
        super().__init__()
        self.threads: list[str] = []

    def post(self, url: str, json: dict[str, Any], timeout: float) -> _Response:
        """Note the calling thread, then answer as KMS does."""
        self.threads.append(threading.current_thread().name)
        return super().post(url, json, timeout)


async def test_kms_calls_run_on_the_shared_storage_pool(tmp_path: Path) -> None:
    """A build's decrypts overlap on the storage pool, not the loop's few threads."""
    kms = _ThreadNoting()
    store, _ = _store(tmp_path, kms)

    assert await store.get(await store.put("sk-live-secret")) == "sk-live-secret"

    assert len(kms.threads) == 2
    assert all(name.startswith("storage") for name in kms.threads)
