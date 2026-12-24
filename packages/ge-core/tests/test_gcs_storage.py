from __future__ import annotations

import asyncio
import base64
import datetime as dt
import errno
import hashlib
import io
import json
import math
import sys
import tarfile
import threading
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import requests
import urllib3
from gcs_test_support import (
    FakeBlob,
    FakeStorageClient,
    digest_of,
    finite_timeouts,
    gcs_storage,
    google_exception,
    key_for,
    native_gcs_module,
)
from google.api_core.exceptions import Forbidden, NotFound, ServiceUnavailable
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError
from google.cloud.storage import Client
from pydantic import ValidationError

import ge_core.adapters.factory as storage_factory
from ge_core.adapters.factory import build_object_storage
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageBackend, StorageSettings
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE
from ge_core.layer_manifest import LayerEntry
from ge_core.storage_stream import CorruptObject, drain

BUCKET = "ticket-119-cas"
PROJECT = "ticket-119-project"
SIGNING_ACCOUNT = "storage-signer@example.iam.gserviceaccount.com"


class AdcLikeCredentials:
    def __init__(
        self, *, valid: bool, refreshed_token: str | None = "refreshed-access-token"
    ) -> None:
        self.valid = valid
        self.token = "existing-token" if valid else None
        self.refreshed_token = refreshed_token
        self.refresh_requests: list[object] = []
        self.refresh_thread_ids: list[int] = []

    def refresh(self, request: object) -> None:
        self.refresh_requests.append(request)
        self.refresh_thread_ids.append(threading.get_ident())
        self.token = self.refreshed_token
        self.valid = True


class BlockingRefreshCredentials(AdcLikeCredentials):
    def __init__(self) -> None:
        super().__init__(valid=False)
        self.refresh_started = threading.Event()
        self.refresh_release = threading.Event()

    def refresh(self, request: object) -> None:
        self.refresh_requests.append(request)
        self.refresh_thread_ids.append(threading.get_ident())
        self.refresh_started.set()
        if not self.refresh_release.wait(timeout=2):
            raise TimeoutError("credential refresh was never released")
        self.token = self.refreshed_token
        self.valid = True


def test_dynamic_import_helper_converts_only_the_expected_missing_module(
    monkeypatch,
) -> None:
    def missing_adapter(_name: str):
        raise ModuleNotFoundError(
            "missing wished-for adapter", name="ge_core.adapters.gcs_storage"
        )

    support = sys.modules["gcs_test_support"]
    monkeypatch.setattr(support.importlib, "import_module", missing_adapter)
    with pytest.raises(pytest.fail.Exception, match="native GCS adapter is missing"):
        native_gcs_module()

    def missing_dependency(_name: str):
        raise ModuleNotFoundError("missing dependency", name="google.cloud")

    monkeypatch.setattr(support.importlib, "import_module", missing_dependency)
    with pytest.raises(ModuleNotFoundError) as caught:
        native_gcs_module()
    assert caught.value.name == "google.cloud"


def _precondition() -> Exception:
    native_gcs_module()
    return google_exception("PreconditionFailed", "generation zero lost")


def test_factory_selects_native_gcs_with_the_configured_bucket(monkeypatch) -> None:
    """The factory builds GcsStorage with the configured bucket and settings."""
    constructed: list[tuple[str, dict[str, object]]] = []

    class RecordingGcsStorage:
        def __init__(self, bucket: str, **kwargs: object) -> None:
            constructed.append((bucket, kwargs))

    monkeypatch.setattr(
        storage_factory, "GcsStorage", RecordingGcsStorage, raising=False
    )
    settings = Settings(
        storage={
            "backend": "gcs",
            "bucket": BUCKET,
            "project": PROJECT,
            "signing_service_account": SIGNING_ACCOUNT,
        }
    )

    selected = build_object_storage(settings)

    assert isinstance(selected, RecordingGcsStorage)
    # `upload_concurrency` is asserted here rather than left to the adapter's
    # own default: the point of the setting is that an operator can change it,
    # and a factory that quietly stopped forwarding it would leave every
    # deployment on the default with nothing going red.
    assert constructed == [
        (
            BUCKET,
            {
                "project": PROJECT,
                "signing_service_account": SIGNING_ACCOUNT,
                "http_pool_size": DEFAULT_HTTP_POOL_SIZE,
                "upload_concurrency": 32,
                "upload_chunk_bytes": 8 * 1024 * 1024,
            },
        )
    ]
    assert set(StorageBackend) == {StorageBackend.LOCAL, StorageBackend.GCS}


def test_factory_forwards_a_configured_upload_concurrency(monkeypatch) -> None:
    """The setting reaches the adapter, not just the settings object."""
    constructed: list[dict[str, object]] = []

    class RecordingGcsStorage:
        def __init__(self, bucket: str, **kwargs: object) -> None:
            constructed.append(kwargs)

    monkeypatch.setattr(
        storage_factory, "GcsStorage", RecordingGcsStorage, raising=False
    )
    settings = Settings(
        storage={
            "backend": "gcs",
            "bucket": BUCKET,
            "project": PROJECT,
            "signing_service_account": SIGNING_ACCOUNT,
            "upload_concurrency": 4,
        }
    )

    build_object_storage(settings)

    assert constructed[0]["upload_concurrency"] == 4


@pytest.mark.parametrize("bucket", [None, ""])
def test_factory_rejects_gcs_without_a_bucket(bucket: str | None) -> None:
    with pytest.raises((ValidationError, ValueError), match="bucket"):
        settings = Settings(
            storage={
                "backend": "gcs",
                "bucket": bucket,
                "project": PROJECT,
                "signing_service_account": SIGNING_ACCOUNT,
            }
        )
        build_object_storage(settings)


@pytest.mark.parametrize("project", [None, "", "   "])
def test_factory_rejects_gcs_without_a_nonempty_project(
    project: str | None,
) -> None:
    with pytest.raises(ValidationError, match="project"):
        Settings(
            storage={
                "backend": "gcs",
                "bucket": BUCKET,
                "project": project,
                "signing_service_account": SIGNING_ACCOUNT,
            }
        )


@pytest.mark.parametrize("signer", [None, ""])
def test_factory_rejects_gcs_without_a_signing_service_account(
    signer: str | None,
) -> None:
    with pytest.raises(ValidationError, match="signing_service_account"):
        Settings(
            storage={
                "backend": "gcs",
                "bucket": BUCKET,
                "project": PROJECT,
                "signing_service_account": signer,
            }
        )


async def test_bytes_use_digest_key_generation_zero_and_verify_reads() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"native google storage bytes"

    stored = await storage.put_bytes(payload, content_type="application/octet-stream")

    assert stored.digest == digest_of(payload)
    assert stored.size_bytes == len(payload)
    assert bucket.upload_calls[0]["key"] == key_for(stored.digest)
    assert bucket.upload_calls[0]["if_generation_match"] == 0
    assert await storage.get_bytes(stored.digest) == payload

    bucket.objects[key_for(stored.digest)].data = b"corrupt"
    with pytest.raises(ValueError, match="digest|sha256|integrity|content"):
        await storage.get_bytes(stored.digest)


async def test_bytes_reject_declared_size_mismatch() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    payload = b"size checked"
    digest = digest_of(payload)
    bucket.put_digest(digest, payload, size_override=len(payload) + 1)

    with pytest.raises(ValueError, match="size|integrity|content"):
        await storage.get_bytes(digest)


async def test_replay_is_conditional_and_costs_no_second_upload() -> None:
    """Re-putting identical bytes is idempotent, and now also free.

    This asserted two conditional uploads until the presence probe landed. The
    guarantee it exists for -- the write is generation-zero conditional and the
    stored bytes are the caller's -- is unchanged; what changed is that the
    second call is settled without sending anything. The replay *verification*
    path is pinned by `test_replay_converges_after_a_generation_zero_race` and
    `test_replay_refuses_corrupt_existing_bytes_without_overwrite`, which lose
    the race rather than repeating a put.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"idempotent replay"

    first = await storage.put_bytes(payload)
    second = await storage.put_bytes(payload)

    assert second == first
    assert len(bucket.upload_calls) == 1
    assert all(call["if_generation_match"] == 0 for call in bucket.upload_calls)
    assert bucket.bytes_for(first.digest) == payload


async def test_replay_converges_after_a_generation_zero_race() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"same bytes from another process"
    digest = digest_of(payload)
    bucket.race_before_create[key_for(digest)] = payload

    stored = await storage.put_bytes(payload)

    assert stored.digest == digest
    assert bucket.bytes_for(digest) == payload
    assert len(bucket.upload_calls) == 1


async def test_replay_refuses_corrupt_existing_bytes_without_overwrite() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"addressed bytes"
    digest = digest_of(payload)
    corrupt = b"different bytes under the requested digest"
    bucket.race_before_create[key_for(digest)] = corrupt

    with pytest.raises(ValueError, match="digest|sha256|integrity|conflict|content"):
        await storage.put_bytes(payload)

    assert bucket.bytes_for(digest) == corrupt
    assert len(bucket.upload_calls) == 1


async def test_replay_is_singleflight_per_digest() -> None:
    client = FakeStorageClient(delay_seconds=0.02)
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"one process one upload"

    results = await asyncio.gather(*(storage.put_bytes(payload) for _ in range(20)))

    assert {item.digest for item in results} == {digest_of(payload)}
    assert len(bucket.upload_calls) == 1


async def test_remote_operations_respect_an_explicit_call_bound() -> None:
    """A caller-set `max_concurrency` still bounds provider calls in flight."""
    client = FakeStorageClient(delay_seconds=0.02)
    bucket = client.bucket(BUCKET)
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, max_concurrency=16
    )

    await asyncio.gather(
        *(storage.put_bytes(f"blob-{index}".encode()) for index in range(48))
    )

    assert 1 < bucket.max_active_operations <= 16


async def test_retries_are_bounded_and_every_call_has_a_finite_timeout() -> None:
    native_gcs_module()
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.failures["upload"] = [
        google_exception("ServiceUnavailable", "transient one"),
        google_exception("ServiceUnavailable", "transient two"),
    ]
    storage = gcs_storage(client, BUCKET)

    stored = await storage.put_bytes(b"eventually stored")

    assert stored.digest == digest_of(b"eventually stored")
    assert len(bucket.upload_calls) == 3
    assert len(finite_timeouts(bucket)) >= len(bucket.remote_calls)
    for _operation, kwargs in bucket.remote_calls:
        timeout = kwargs.get("timeout")
        assert timeout is not None
        values = timeout if isinstance(timeout, tuple) else (timeout,)
        assert all(math.isfinite(float(value)) and float(value) > 0 for value in values)

    failing_client = FakeStorageClient()
    failing_bucket = failing_client.bucket(BUCKET)
    failing_bucket.failures["upload"] = [
        google_exception("ServiceUnavailable", f"persistent {index}")
        for index in range(10)
    ]
    failing_storage = gcs_storage(failing_client, BUCKET)
    with pytest.raises(Exception, match="persistent"):
        await failing_storage.put_bytes(b"never acknowledged")
    assert 1 < len(failing_bucket.upload_calls) <= 4


def _read_timeout() -> Exception:
    """The `ReadTimeout` requests raises when GCS stops answering an upload."""
    return requests.exceptions.ReadTimeout(
        urllib3.exceptions.ReadTimeoutError(
            None,  # type: ignore[arg-type]
            "/upload/storage/v1/b/ticket-119-cas/o",
            "Read timed out. (read timeout=30.0)",
        )
    )


def _connection_reset() -> Exception:
    """The `ConnectionError` requests raises when GCS drops a pooled connection."""
    return requests.exceptions.ConnectionError(
        urllib3.exceptions.ProtocolError(
            "Connection aborted.",
            ConnectionResetError(104, "Connection reset by peer"),
        )
    )


async def test_transport_timeouts_and_resets_are_retried_until_the_put_lands() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.failures["exists"] = [_connection_reset()]
    bucket.failures["upload"] = [_read_timeout(), _connection_reset()]
    storage = gcs_storage(client, BUCKET)

    stored = await storage.put_bytes(b"published after a slow minute")

    assert stored.digest == digest_of(b"published after a slow minute")
    assert bucket.bytes_for(stored.digest) == b"published after a slow minute"
    assert len(bucket.upload_calls) == 3


async def test_a_credential_refresh_that_loses_the_network_is_retried() -> None:
    """The 2026-10-11 launch 500: google-auth wraps a dropped route in TransportError
    while refreshing its token, on the same `get_prefix` read admission makes."""
    from google.auth.exceptions import TransportError

    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    stored = await storage.put_bytes(b"task bundle bytes")
    dropped = requests.exceptions.ConnectionError(
        "Connection aborted.", OSError(65, "No route to host")
    )
    bucket.failures["reload"] = [TransportError(dropped)]

    assert await storage.get_prefix(stored.digest, 4) == b"task"


async def test_upload_whose_reply_timed_out_is_settled_by_metadata_on_retry(
    tmp_path: Path,
) -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    bucket.lost_upload_replies = [_read_timeout()]
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "object.bin"
    source.write_bytes(b"committed, reply lost")
    digest = digest_of(b"committed, reply lost")

    stored = await storage.put_file(source, expected_digest=digest)

    assert stored.digest == digest
    assert [call["if_generation_match"] for call in bucket.upload_calls] == [0, 0]
    assert bucket.download_to_filename_calls == 0
    assert bucket.bytes_for(digest) == b"committed, reply lost"


async def test_transport_failures_stay_bounded_and_surface_once_exhausted() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.failures["upload"] = [_read_timeout() for _ in range(10)]
    storage = gcs_storage(client, BUCKET)

    with pytest.raises(requests.exceptions.ReadTimeout):
        await storage.put_bytes(b"never acknowledged")
    assert len(bucket.upload_calls) == 4


async def test_cancellation_withholds_ack_and_exact_retry_verifies_completion() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    bucket.block_uploads = True
    storage = gcs_storage(client, BUCKET)
    payload = b"safe after caller cancellation"
    digest = digest_of(payload)

    pending = asyncio.create_task(storage.put_bytes(payload))
    assert await asyncio.to_thread(bucket.block_started.wait, 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    bucket.block_release.set()
    assert await asyncio.to_thread(bucket.upload_complete.wait, 5)
    assert bucket.bytes_for(digest) == payload

    bucket.block_uploads = False
    replay = await storage.put_bytes(payload)
    assert replay.digest == digest
    assert bucket.bytes_for(digest) == payload


async def test_put_file_refuses_when_source_mutates_during_generation_zero_replay(
    tmp_path: Path,
) -> None:
    """A source that changes mid-upload must never be trusted as published.

    The fake blob reads the file's bytes for upload *before* blocking, so the
    upload itself always carries the pre-mutation content. What must fail is
    the caller trusting that publication: once the fake's generation-zero
    create loses the race and `put_file` falls into the replay verification
    path, it re-hashes `source` from disk. A mutation made while the upload was
    blocked shows up there, and the contract is that `put_file` raises instead
    of handing back a receipt.

    The winner arrives via `race_before_create` rather than being seeded up
    front. Seeding it would mean the object is already in the bucket when the
    presence probe runs, so no upload would happen at all and this window would
    never open -- which is the probe working, not this guard being tested.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    bucket.block_uploads = True
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "evidence.bin"
    original = b"ticket-116-streamed-evidence\n"
    source.write_bytes(original)
    digest = digest_of(original)
    bucket.race_before_create[key_for(digest)] = original

    pending = asyncio.create_task(storage.put_file(source, expected_digest=digest))
    assert await asyncio.to_thread(bucket.block_started.wait, 1)
    source.write_bytes(b"mutated while the upload was staged\n")
    bucket.block_release.set()

    with pytest.raises(ValueError, match="staged source changed"):
        await pending

    bucket.block_uploads = False


async def test_put_file_refuses_when_source_mutates_during_a_winning_upload(
    tmp_path: Path,
) -> None:
    """A same-size mutation during a *winning* create must be caught too.

    The replay path (above) re-hashes `source` after downloading the winner,
    but nothing else forces a rehash when generation-zero creation succeeds on
    the first try -- `_upload_file`'s own post-upload check only compares
    size, because it is verifying against its own already-hashed bytes. A
    same-length mutation would sail past that size check, so this pins that
    `put_file` rehashes `source` from disk once more after publishing and
    refuses to hand back a receipt if it no longer matches.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.block_uploads = True
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "evidence.bin"
    original = b"ticket-116-streamed-evidence\n"
    source.write_bytes(original)
    digest = digest_of(original)

    pending = asyncio.create_task(storage.put_file(source, expected_digest=digest))
    assert await asyncio.to_thread(bucket.block_started.wait, 1)
    mutated = b"ticket-116-streamed-EVIDENCE\n"
    assert len(mutated) == len(original)
    source.write_bytes(mutated)
    bucket.block_release.set()

    with pytest.raises(ValueError, match="staged source changed"):
        await pending

    bucket.block_uploads = False
    # The mutated bytes did land in the bucket under the original digest --
    # the point of the refusal is that the caller is never told so.
    assert bucket.bytes_for(digest) == original


async def test_pagination_fetches_one_provider_page_at_a_time() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    expected: list[str] = []
    for index in range(1001):
        payload = f"listed-{index:04d}".encode()
        digest = digest_of(payload)
        expected.append(digest)
        bucket.put_digest(digest, payload)

    iterator = storage.iter_digests()
    first = await anext(iterator)

    assert first in expected
    assert bucket.pages_requested == 1

    listed = [first]
    listed.extend([digest async for digest in iterator])
    assert set(listed) == set(expected)
    assert bucket.pages_requested == 11


async def test_pagination_retries_a_transient_page_fetch_without_truncation() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    expected: list[str] = []
    for index in range(201):
        payload = f"retry-listed-{index:04d}".encode()
        digest = digest_of(payload)
        expected.append(digest)
        bucket.put_digest(digest, payload)
    bucket.list_page_failures["opaque-page:100"] = [
        google_exception("ServiceUnavailable", "transient page fetch")
    ]
    storage = gcs_storage(client, BUCKET)

    listed = [digest async for digest in storage.iter_digests()]

    assert listed == sorted(expected, key=key_for)
    assert bucket.pages_requested == 4


async def test_pagination_raises_when_transient_page_retries_are_exhausted() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    for index in range(201):
        payload = f"persistently-failing-list-{index:04d}".encode()
        bucket.put_digest(digest_of(payload), payload)
    failures = [
        google_exception("ServiceUnavailable", f"persistent page fetch {attempt}")
        for attempt in range(4)
    ]
    bucket.list_page_failures["opaque-page:100"] = failures.copy()
    storage = gcs_storage(client, BUCKET)

    with pytest.raises(type(failures[0]), match="persistent page fetch 3"):
        _ = [digest async for digest in storage.iter_digests()]

    assert bucket.pages_requested == 5


@pytest.mark.parametrize("caller_prefix", ["abc", "sha256:abc"])
async def test_digest_prefix_is_pushed_to_lazy_retried_pages_with_opaque_tokens(
    caller_prefix: str,
) -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    matching = [f"sha256:abc{index:061x}" for index in range(101)]
    outside_prefix = "sha256:" + "abd" + "2" * 61
    for digest in [*matching, outside_prefix]:
        bucket.put_digest(digest, digest.encode())
    bucket.list_page_failures["opaque-page:100"] = [
        google_exception("ServiceUnavailable", "retry narrowed page")
    ]
    storage = gcs_storage(client, BUCKET)

    iterator = storage.iter_digests(caller_prefix)
    assert await anext(iterator) == matching[0]
    assert bucket.pages_requested == 1

    assert [digest async for digest in iterator] == matching[1:]
    assert bucket.pages_requested == 3
    assert [call["prefix"] for call in bucket.list_calls] == [
        "sha256/ab/c",
        "sha256/ab/c",
        "sha256/ab/c",
    ]
    assert [call["page_token"] for call in bucket.list_calls] == [
        None,
        "opaque-page:100",
        "opaque-page:100",
    ]


def _ttl_seconds(expiration: dt.timedelta | dt.datetime | int | float) -> int:
    if isinstance(expiration, dt.timedelta):
        return int(expiration.total_seconds())
    if isinstance(expiration, dt.datetime):
        return int((expiration - dt.datetime.now(expiration.tzinfo)).total_seconds())
    return int(expiration)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, 900), (-10, 1), (0, 1), (1, 1), (900, 900), (901, 900)],
)
async def test_signed_urls_clamp_ttl_and_target_only_the_digest(
    requested: int | None, expected: int
) -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    credentials = AdcLikeCredentials(valid=True)
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=credentials,
        signing_service_account=SIGNING_ACCOUNT,
    )
    digest = digest_of(b"private object")
    bucket.put_digest(digest, b"private object")
    caller_thread = threading.get_ident()

    url = (
        await storage.url_for(digest)
        if requested is None
        else await storage.url_for(digest, expires_seconds=requested)
    )

    call = bucket.signed_calls[-1]
    assert call["key"] == key_for(digest)
    assert call["method"] == "GET"
    assert call["version"] == "v4"
    assert call["service_account_email"] == SIGNING_ACCOUNT
    assert call["access_token"] == "existing-token"
    assert _ttl_seconds(call["expiration"]) == expected
    assert bucket.signed_thread_ids[-1] != caller_thread
    assert key_for(digest) in url


async def test_signed_urls_refresh_keyless_adc_credentials() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    credentials = AdcLikeCredentials(valid=False)
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=credentials,
        signing_service_account=SIGNING_ACCOUNT,
    )
    digest = digest_of(b"refresh before signing")
    bucket.put_digest(digest, b"refresh before signing")
    caller_thread = threading.get_ident()

    await storage.url_for(digest, expires_seconds=901)

    assert len(credentials.refresh_requests) == 1
    assert credentials.refresh_requests[0].__class__.__name__ == "Request"
    assert credentials.refresh_thread_ids[0] != caller_thread
    assert bucket.signed_thread_ids[-1] != caller_thread
    call = bucket.signed_calls[-1]
    assert call["service_account_email"] == SIGNING_ACCOUNT
    assert call["access_token"] == "refreshed-access-token"
    assert call["key"] == key_for(digest)
    assert call["version"] == "v4"
    assert call["method"] == "GET"
    assert _ttl_seconds(call["expiration"]) == 900
    assert "private_key" not in call
    assert "credentials" not in call
    assert not hasattr(credentials, "signer")


async def test_simultaneous_signed_urls_share_one_credential_refresh() -> None:
    client = FakeStorageClient()
    credentials = BlockingRefreshCredentials()
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=credentials,
        signing_service_account=SIGNING_ACCOUNT,
    )
    digest = digest_of(b"simultaneous signing")
    pending = [asyncio.create_task(storage.url_for(digest)) for _ in range(8)]

    assert await asyncio.to_thread(credentials.refresh_started.wait, 1)
    await asyncio.sleep(0.1)
    refreshes_while_blocked = len(credentials.refresh_requests)
    credentials.refresh_release.set()
    urls = await asyncio.gather(*pending)

    assert refreshes_while_blocked == 1
    assert len(credentials.refresh_requests) == 1
    assert len(urls) == 8
    assert len(client.bucket(BUCKET).signed_calls) == 8


async def test_signed_url_refresh_and_iam_signing_do_not_block_the_event_loop() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.block_signing = True
    credentials = AdcLikeCredentials(valid=False)
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=credentials,
        signing_service_account=SIGNING_ACCOUNT,
    )
    digest = digest_of(b"nonblocking signing")

    pending = asyncio.create_task(storage.url_for(digest))
    try:
        assert await asyncio.to_thread(bucket.signing_started.wait, 1)
        assert not pending.done()
    finally:
        bucket.signing_release.set()

    assert key_for(digest) in await pending


async def test_signed_url_fails_typed_when_signing_configuration_is_missing() -> None:
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=FakeStorageClient()
    )

    with pytest.raises(ValueError, match="signing_service_account"):
        await storage.url_for(digest_of(b"missing signing configuration"))


async def test_signed_url_fails_typed_when_adc_refresh_produces_no_token() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    credentials = AdcLikeCredentials(valid=False, refreshed_token=None)
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=credentials,
        signing_service_account=SIGNING_ACCOUNT,
    )

    with pytest.raises(RefreshError, match="access token"):
        await storage.url_for(digest_of(b"tokenless ADC"))

    assert bucket.signed_calls == []


@pytest.fixture
def bucket_requests(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Run native startup with an anonymous SDK client and offline responses."""
    # The SDK can issue a background GET for tracing during list_blobs.
    monkeypatch.setenv("DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA", "true")
    module = native_gcs_module()
    credentials = AnonymousCredentials()
    client = Client(project=PROJECT, credentials=credentials)
    monkeypatch.setattr(
        module.google.auth, "default", Mock(return_value=(credentials, PROJECT))
    )
    monkeypatch.setattr(module, "gcs_client", Mock(return_value=client))
    request = Mock()
    monkeypatch.setattr(client._connection, "api_request", request)
    return request


def test_native_bucket_loads_placement(bucket_requests: Mock) -> None:
    """A configurable dual-region exposes its member regions after list validation."""
    bucket_requests.side_effect = [
        {"kind": "storage#objects"},
        {
            "name": BUCKET,
            "location": "US",
            "locationType": "dual-region",
            "customPlacementConfig": {"dataLocations": ["US-CENTRAL1", "US-EAST4"]},
        },
    ]
    store = native_gcs_module().GcsStorage(BUCKET, project=PROJECT)

    assert [call.kwargs["path"] for call in bucket_requests.call_args_list] == [
        f"/b/{BUCKET}/o",
        f"/b/{BUCKET}",
    ]
    assert store.location == "us"
    assert store.data_locations == frozenset({"us-central1", "us-east4"})
    assert store.placement_known is True


@pytest.mark.parametrize(
    ("metadata", "location", "members", "known"),
    [
        ({"location": " US-EAST1 ", "locationType": "region"}, "us-east1", set(), True),
        ({"location": "EU", "locationType": "multi-region"}, "eu", set(), True),
        ({"location": "NAM4", "locationType": "dual-region"}, "nam4", set(), True),
        ({}, None, set(), False),
        ({"location": " "}, None, set(), False),
        ({"location": 7}, None, set(), False),
        ({"location": "US"}, "us", set(), False),
        ({"location": "US", "locationType": "dual-region"}, "us", set(), False),
        ({"location": "US", "locationType": "DUAL-REGION"}, "us", set(), False),
        *[
            (
                {
                    "location": "US",
                    "locationType": "dual-region",
                    "customPlacementConfig": config,
                },
                "us",
                set(),
                False,
            )
            for config in [None, {}, {"dataLocations": "US-EAST4"}]
        ],
        (
            {
                "location": "US",
                "locationType": "dual-region",
                "customPlacementConfig": {"dataLocations": [" US-EAST4 ", None, "", 1]},
            },
            "us",
            {"us-east4"},
            False,
        ),
    ],
)
def test_bucket_placement_metadata(
    bucket_requests: Mock, metadata, location, members, known
) -> None:
    """Distinguish complete placements from incomplete dual-region metadata."""
    bucket_requests.side_effect = [{}, {"name": BUCKET, **metadata}]
    store = native_gcs_module().GcsStorage(BUCKET, project=PROJECT)
    assert store.location == location
    assert store.data_locations == frozenset(members)
    assert store.placement_known is known


@pytest.mark.parametrize(
    ("location", "kind", "members"),
    [
        ("US", "dual-region", ["US-CENTRAL1", "US-EAST1"]),
        ("EU", "dual-region", ["EUROPE-WEST4", "EUROPE-NORTH1"]),
        ("US", "dual-region", ["US-EAST5", "US-WEST1"]),
        ("EU", "dual-region", ["EUROPE-WEST8", "EUROPE-WEST12"]),
        ("EU", "dual-region", ["EUROPE-WEST10", "EUROPE-WEST3"]),
        ("ASIA", "dual-region", ["ASIA-EAST1", "ASIA-EAST2"]),
        ("US-EAST1-B", "zone", None),
        ("bogus1", None, None),
        ("bogus1", "region", None),
        ("us-east999", "region", None),
        ("IN", "dual-region", ["asia-southeast1", "asia-southeast2"]),
        ("DE", "dual-region", ["europe-west8", "europe-west12"]),
        ("bogus1", "dual-region", None),
        ("bogus", "multi-region", None),
        ("EUROPE", "multi-region", None),
        ("US-EAST1", "dual-region", None),
        ("US-EAST1", "multi-region", None),
        ("US-EAST1", "unknown", None),
        ("NAM4", "region", None),
        ("US", "dual-region", ["some", "strings"]),
        ("US", "dual-region", ["US-EAST4", "us-east4 "]),
        ("US", "dual-region", ["US-EAST4", "EUROPE-WEST1"]),
        ("US", "dual-region", ["US-EAST4", "US-CENTRAL1", None]),
        ("US", "dual-region", ["US-EAST4", "US-CENTRAL1", "US-EAST4"]),
        ("US", "multi-region", ["US-EAST4", "US-CENTRAL1"]),
        ("US-EAST1", "region", ["US-EAST4", "US-CENTRAL1"]),
        ("NAM4", "dual-region", ["US-EAST4", "US-CENTRAL1"]),
    ],
)
def test_conflicting_bucket_placement_is_unknown(
    bucket_requests: Mock, location, kind, members
) -> None:
    """Malformed codes, inconsistent types and invalid pairs cannot verify placement."""
    metadata = {"name": BUCKET, "location": location}
    if kind is not None:
        metadata["locationType"] = kind
    if members is not None:
        metadata["customPlacementConfig"] = {"dataLocations": members}
    bucket_requests.side_effect = [{}, metadata]
    store = native_gcs_module().GcsStorage(BUCKET, project=PROJECT)
    assert store.location == location.lower()
    assert store.placement_known is False


@pytest.mark.parametrize(
    ("area", "left", "right"),
    [
        ("ASIA", "ASIA-EAST1", "ASIA-SOUTHEAST1"),
        ("AU", "AUSTRALIA-SOUTHEAST1", "AUSTRALIA-SOUTHEAST2"),
        ("CA", "NORTHAMERICA-NORTHEAST1", "NORTHAMERICA-NORTHEAST2"),
        ("DE", "EUROPE-WEST3", "EUROPE-WEST10"),
        ("EU", "EUROPE-WEST3", "EUROPE-WEST8"),
        ("IN", "ASIA-SOUTH1", "ASIA-SOUTH2"),
        ("IT", "EUROPE-WEST12", "EUROPE-WEST8"),
        ("US", "US-EAST5", "US-CENTRAL1"),
        ("US", "US-EAST1", "US-EAST5"),
    ],
)
def test_configurable_bucket_pair(bucket_requests: Mock, area, left, right) -> None:
    """A pair must use its documented area code, in either member order."""
    bucket_requests.side_effect = [
        {},
        {
            "name": BUCKET,
            "location": area,
            "locationType": "dual-region",
            "customPlacementConfig": {"dataLocations": [left, right]},
        },
    ]
    store = native_gcs_module().GcsStorage(BUCKET, project=PROJECT)
    assert store.placement_known is True


def test_injected_bucket_placement_stays_offline() -> None:
    """Opening an injected client only reads metadata it already has."""
    client = Client(project=PROJECT, credentials=AnonymousCredentials())
    bucket = client.bucket(BUCKET)
    with (
        patch.object(client, "bucket", return_value=bucket),
        patch.object(client._connection, "api_request") as request,
    ):
        store = native_gcs_module().GcsStorage(BUCKET, project=PROJECT, client=client)
        assert store.placement_known is False
        bucket._set_properties({"location": "US-WEST1", "locationType": "region"})
        assert store.location == "us-west1"
        assert store.placement_known is True
        request.assert_not_called()


def test_transient_bucket_reload_does_not_repeat_a_successful_list(
    bucket_requests: Mock,
) -> None:
    """Retry a failing list and reload independently."""
    bucket_requests.side_effect = [
        ServiceUnavailable("list"),
        {},
        ServiceUnavailable("reload"),
        {"location": "ASIA", "locationType": "multi-region"},
    ]
    module = native_gcs_module()
    with patch.object(module, "_backoff_delay", return_value=0.0) as backoff:
        store = module.GcsStorage(BUCKET, project=PROJECT)
    assert store.location == "asia"
    assert store.placement_known is True
    assert [call.kwargs["path"] for call in bucket_requests.call_args_list] == [
        f"/b/{BUCKET}/o",
        f"/b/{BUCKET}/o",
        f"/b/{BUCKET}",
        f"/b/{BUCKET}",
    ]
    assert all(
        call.kwargs["retry"] is None and call.kwargs["timeout"] == 30
        for call in bucket_requests.call_args_list
    )
    assert [call.args[0] for call in backoff.call_args_list] == [0, 0]


def test_backoff_delay_jitters_over_the_exponential_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each sleeping attempt's ceiling doubles from the 50 ms base."""
    module = native_gcs_module()
    drawn: list[tuple[float, float]] = []
    monkeypatch.setattr(
        module.random, "uniform", lambda lo, hi: (drawn.append((lo, hi)), 0.0)[1]
    )
    # Attempts 0..2 sleep; attempt 3 raises before sleeping (_MAX_ATTEMPTS == 4).
    for attempt in range(3):
        module._backoff_delay(attempt)
    assert drawn == [(0, 0.05), (0, 0.1), (0, 0.2)]


@pytest.mark.parametrize(
    ("error", "attempts"),
    [(Forbidden("denied"), 1), (NotFound("gone"), 1), (ServiceUnavailable("busy"), 4)],
)
def test_optional_bucket_reload_failure_leaves_placement_unknown(
    bucket_requests: Mock, error, attempts
) -> None:
    """A metadata failure after listing leaves the store usable."""
    bucket_requests.side_effect = [{}, *([error] * attempts)]
    module = native_gcs_module()
    with patch.object(module, "_backoff_delay", return_value=0.0) as backoff:
        store = module.GcsStorage(BUCKET, project=PROJECT)
    assert store.location is None
    assert store.data_locations == frozenset()
    assert store.placement_known is False
    assert [call.kwargs["path"] for call in bucket_requests.call_args_list] == [
        f"/b/{BUCKET}/o",
        *([f"/b/{BUCKET}"] * attempts),
    ]
    assert [call.args[0] for call in backoff.call_args_list] == [0, 1, 2][
        : attempts - 1
    ]


@pytest.mark.parametrize(
    ("error", "expected", "attempts"),
    [
        (NotFound("gone"), FileNotFoundError, 1),
        (Forbidden("denied"), Forbidden, 1),
        (ServiceUnavailable("busy"), ServiceUnavailable, 4),
    ],
)
def test_bucket_list_failure_still_stops_startup(
    bucket_requests: Mock, error, expected, attempts
) -> None:
    """List validation must succeed before the optional metadata call."""
    bucket_requests.side_effect = error
    with patch("time.sleep"), pytest.raises(expected):
        native_gcs_module().GcsStorage(BUCKET, project=PROJECT)
    assert [call.kwargs["path"] for call in bucket_requests.call_args_list] == [
        f"/b/{BUCKET}/o"
    ] * attempts


def test_storage_placement_settings_are_optional() -> None:
    """Location hints can be provided separately from SDK evidence."""
    defaults = StorageSettings()
    assert defaults.region is None
    assert defaults.data_locations == []
    settings = StorageSettings(region="us", data_locations=["us-central1", "us-east4"])
    assert settings.region == "us"
    assert settings.data_locations == ["us-central1", "us-east4"]


def test_native_client_uses_configured_project_for_adc_quota_and_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = native_gcs_module()
    credentials = AdcLikeCredentials(valid=True)
    client = FakeStorageClient()
    monkeypatch.setattr(client, "_http", requests.Session(), raising=False)
    default_calls: list[dict[str, object]] = []
    client_calls: list[dict[str, object]] = []

    def auth_default(**kwargs):
        default_calls.append(kwargs)
        return credentials, "ambient-project-must-not-be-used"

    monkeypatch.setattr(module.google.auth, "default", auth_default)

    def client_factory(**kwargs):
        client_calls.append(kwargs)
        return client

    monkeypatch.setattr(module.storage, "Client", client_factory)

    module.GcsStorage(
        BUCKET,
        project=PROJECT,
        signing_service_account=SIGNING_ACCOUNT,
    )

    assert default_calls == [
        {
            "scopes": ("https://www.googleapis.com/auth/cloud-platform",),
            "quota_project_id": PROJECT,
        }
    ]
    assert client_calls == [{"credentials": credentials, "project": PROJECT}]


async def test_spec_review_extract_streams_verified_archive_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "archive-source"
    source.mkdir()
    (source / "payload.txt").write_bytes(b"streamed archive\n")
    archive = LocalFileStorage.archive_dir(source)
    stored = await storage.put_bytes(archive)

    async def whole_archive_read(_digest: str) -> bytes:
        pytest.fail("extract_dir called _read_bytes")

    monkeypatch.setattr(storage, "_read_bytes", whole_archive_read)
    target = tmp_path / "archive-target"
    await storage.extract_dir(stored.digest, target)

    assert (target / "payload.txt").read_bytes() == b"streamed archive\n"
    assert bucket.download_as_bytes_calls == 0
    assert bucket.download_to_filename_calls == 1


async def test_get_prefix_uses_a_bounded_range_read() -> None:
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    stored = await storage.put_bytes(b"leading and trailing bytes")

    assert await storage.get_prefix(stored.digest, 7) == b"leading"
    assert client.bucket(BUCKET).download_as_bytes_calls == 1


async def test_spec_review_extract_cleans_corrupt_archive(tmp_path: Path) -> None:
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    stored = await storage.put_bytes(b"not a gzip tar archive")
    target = tmp_path / "corrupt-archive-target"

    with pytest.raises((OSError, tarfile.TarError)):
        await storage.extract_dir(stored.digest, target)

    assert not target.exists()


async def test_spec_review_extract_cleans_partial_target_on_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "cancel-source"
    source.mkdir()
    (source / "payload.txt").write_bytes(b"payload\n")
    stored = await storage.put_bytes(LocalFileStorage.archive_dir(source))
    started = threading.Event()
    release = threading.Event()
    complete = threading.Event()

    def blocking_extractall(
        _archive,
        path: str | Path = ".",
        members=None,
        *,
        numeric_owner: bool = False,
        filter=None,
    ) -> None:
        del members, numeric_owner, filter
        target = Path(path)
        target.mkdir(parents=True, exist_ok=True)
        (target / "partial.txt").write_bytes(b"partial")
        started.set()
        try:
            if not release.wait(timeout=5):
                raise TimeoutError("test extraction was never released")
        finally:
            complete.set()

    monkeypatch.setattr(tarfile.TarFile, "extractall", blocking_extractall)
    target = tmp_path / "cancel-target"
    pending = asyncio.create_task(storage.extract_dir(stored.digest, target))
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await asyncio.to_thread(complete.wait, 5)
    await asyncio.sleep(0)

    assert not target.exists()


async def test_materialisation_filesystem_work_does_not_block_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = native_gcs_module()
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    source = tmp_path / "layer-source"
    source.mkdir()
    (source / "empty").mkdir()
    (source / "payload.txt").write_bytes(b"layered\n")
    layered = await storage.put_dir_layered(source)
    caller_thread = threading.get_ident()
    thread_ids: dict[str, list[int]] = {
        "validate_target": [],
        "create_target": [],
        "prepare_entry": [],
        "publish_entry": [],
    }

    validate_target = module._validate_materialisation_target
    create_target = module._create_materialisation_target
    prepare_entry = module._prepare_layer_entry
    publish_entry = module._publish_layer_entry

    def tracked_validate_target(target: Path) -> bool:
        thread_ids["validate_target"].append(threading.get_ident())
        return validate_target(target)

    def tracked_create_target(target: Path) -> None:
        thread_ids["create_target"].append(threading.get_ident())
        create_target(target)

    def tracked_prepare_entry(
        target: Path, entry: LayerEntry
    ) -> tuple[Path, Path] | None:
        thread_ids["prepare_entry"].append(threading.get_ident())
        return prepare_entry(target, entry)

    def tracked_publish_entry(staged: Path, output: Path, mode: int) -> None:
        thread_ids["publish_entry"].append(threading.get_ident())
        publish_entry(staged, output, mode)

    monkeypatch.setattr(
        module, "_validate_materialisation_target", tracked_validate_target
    )
    monkeypatch.setattr(module, "_create_materialisation_target", tracked_create_target)
    monkeypatch.setattr(module, "_prepare_layer_entry", tracked_prepare_entry)
    monkeypatch.setattr(module, "_publish_layer_entry", tracked_publish_entry)

    target = tmp_path / "layer-target"
    await storage.materialise_dir(layered.digest, target)

    assert (target / "payload.txt").read_bytes() == b"layered\n"
    assert (target / "empty").is_dir()
    assert all(thread_ids.values())
    assert all(
        thread_id != caller_thread
        for operation_threads in thread_ids.values()
        for thread_id in operation_threads
    )


@pytest.mark.parametrize(
    "operation_name",
    [
        "_validate_materialisation_target",
        "_create_materialisation_target",
        "_prepare_layer_entry",
        "_publish_layer_entry",
    ],
)
async def test_materialisation_cancellation_waits_for_filesystem_work_before_cleanup(
    operation_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = native_gcs_module()
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    source = tmp_path / f"cancel-source-{operation_name}"
    source.mkdir()
    (source / "payload.txt").write_bytes(b"layered\n")
    layered = await storage.put_dir_layered(source)
    operation = getattr(module, operation_name)
    started = threading.Event()
    release = threading.Event()

    def blocking_operation(*args, **kwargs):
        result = operation(*args, **kwargs)
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test filesystem operation was never released")
        return result

    monkeypatch.setattr(module, operation_name, blocking_operation)
    target = tmp_path / f"cancel-target-{operation_name}"
    pending = asyncio.create_task(storage.materialise_dir(layered.digest, target))
    assert await asyncio.to_thread(started.wait, 5)

    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert not target.exists()


async def test_spec_review_materialisations_are_bounded_to_two(
    tmp_path: Path,
) -> None:
    client = FakeStorageClient(delay_seconds=0.02)
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    layered_source = tmp_path / "layered-source"
    layered_source.mkdir()
    (layered_source / "payload.txt").write_bytes(b"layered\n")
    layered = await storage.put_dir_layered(layered_source)
    archive_source = tmp_path / "archive-concurrency-source"
    archive_source.mkdir()
    (archive_source / "payload.txt").write_bytes(b"archive\n")
    archive = await storage.put_dir(archive_source)
    bucket.max_active_operations = 0

    await asyncio.gather(
        *(
            storage.materialise_dir(layered.digest, tmp_path / f"layered-{index}")
            for index in range(3)
        ),
        *(
            storage.extract_dir(archive.digest, tmp_path / f"archive-{index}")
            for index in range(3)
        ),
    )

    assert bucket.max_active_operations == 2


async def test_invalid_digest_fails_before_any_google_operation() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)

    with pytest.raises(ValueError, match="sha256|digest"):
        await storage.url_for("md5:deadbeef")

    assert bucket.remote_calls == []
    assert bucket.signed_calls == []


# ---------------------------------------------------------------------------
# Ticket 116 M4: a duplicate put must cost a metadata stat, not a download.
#
# Measured on the APEX corpus: 169.5 GB of logical content in 11.3 GB of
# distinct objects, a 15x ratio. Under the download-to-verify path every one of
# those duplicates is a failed upload *plus* a full GET, so publishing the
# corpus would pull roughly 158 GB back out of the bucket to re-verify bytes
# the run is holding on local disk. These tests pin the cost, not just the
# correctness: an adapter that is right and downloads anyway still fails here.


async def test_a_duplicate_put_is_verified_from_metadata_without_downloading(
    tmp_path: Path,
) -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "duplicate.bin"
    source.write_bytes(b"the same bytes, offered twice")
    digest = digest_of(source.read_bytes())

    first = await storage.put_file(source, expected_digest=digest)
    second = await storage.put_file(source, expected_digest=digest)

    assert second == first
    # One upload, not two: the probe settles the repeat before it is sent.
    assert len(bucket.upload_calls) == 1
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0
    assert bucket.bytes_for(digest) == source.read_bytes()


async def test_a_duplicate_put_of_bytes_is_verified_from_metadata_too() -> None:
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"manifest bytes, offered twice"

    first = await storage.put_bytes(payload)
    second = await storage.put_bytes(payload)

    assert second == first
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_a_duplicate_put_still_refuses_content_that_is_not_its_digest(
    tmp_path: Path,
) -> None:
    """The precheck may not be cheaper by being weaker.

    Someone else's object sitting under our key with different content has to
    be refused exactly as loudly as before -- and still without a download,
    because `md5Hash` already answers the question.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "addressed.bin"
    source.write_bytes(b"addressed bytes")
    digest = digest_of(source.read_bytes())
    # Same length, different content: a size check alone would wave this
    # through, which is why the precheck compares the hash and not the size.
    bucket.race_before_create[key_for(digest)] = b"corrupted bytes"

    with pytest.raises(ValueError, match="digest|sha256|integrity|conflict|content"):
        await storage.put_file(source, expected_digest=digest)

    assert bucket.bytes_for(digest) == b"corrupted bytes"
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_a_duplicate_put_falls_back_to_download_when_md5_is_absent(
    tmp_path: Path,
) -> None:
    """Composite objects carry no `md5Hash`, and must still be verified.

    The precheck is an optimisation over a correctness guarantee, so when the
    metadata cannot answer the question the adapter has to go and read the
    bytes rather than assume.

    The second put goes through a **fresh adapter**: within one instance the
    digest is already in `_present` from the first write, and a memo hit is a
    correct answer -- this process verified it. What needs exercising is a
    process meeting an object it has never confirmed, whose metadata cannot
    settle it.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "composite.bin"
    source.write_bytes(b"assembled by compose")
    digest = digest_of(source.read_bytes())

    await storage.put_file(source, expected_digest=digest)
    bucket.objects[key_for(digest)].md5_suppressed = True
    await gcs_storage(client, BUCKET).put_file(source, expected_digest=digest)

    assert bucket.download_to_filename_calls == 1


async def test_publishing_n_fold_duplication_downloads_nothing(
    tmp_path: Path,
) -> None:
    """The corpus-shaped case, at the shape that made it matter.

    Twelve task trees over three distinct files is the same 15x sharing the
    APEX corpus has. Every put after the first is a duplicate, and the whole
    publication has to come in at zero object downloads -- that is the
    difference between an 11 GB upload and an 11 GB upload plus 158 GB of
    egress.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    shared = {
        "world.txt": b"world content shared by every task\n",
        "tools.json": b'{"shared": true}\n',
        "readme.md": b"# shared\n",
    }
    for index in range(12):
        tree = tmp_path / f"task-{index:02d}"
        tree.mkdir()
        for name, payload in shared.items():
            (tree / name).write_bytes(payload)
        await storage.put_dir_layered(tree)

    distinct = {digest_of(payload) for payload in shared.values()}
    assert len(distinct) == 3
    assert all(bucket.bytes_for(digest) for digest in distinct)
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_a_duplicate_put_sends_no_body_at_all(tmp_path: Path) -> None:
    """The half the metadata check alone does not fix.

    `upload_from_filename` sends a small object as one request and GCS only
    evaluates `if_generation_match=0` after receiving it, so verifying *after*
    a refused put still puts every duplicate byte on the wire. Measured on the
    real APEX upload that was 33.19 GB sent to store 7.87 GB and climbing, on a
    corpus of 85,190 files averaging 133 KB.

    So the probe comes first, and the assertion is about `upload_calls` -- what
    was actually sent -- rather than about what was stored.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "shared.bin"
    source.write_bytes(b"world content shared by every task")
    digest = digest_of(source.read_bytes())

    await storage.put_file(source, expected_digest=digest)
    assert len(bucket.upload_calls) == 1

    for _ in range(10):
        await storage.put_file(source, expected_digest=digest)

    assert len(bucket.upload_calls) == 1
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_content_already_in_the_bucket_is_never_re_sent(tmp_path: Path) -> None:
    """A resumed publication must not re-upload what a previous run stored.

    This is the case that made it worth fixing rather than noting: an upload
    interrupted at 55% left 4,712 objects in the bucket, and putting first
    would have re-sent every one of their bodies to be told they were already
    there.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = gcs_storage(client, BUCKET)
    payload = b"stored by an earlier run"
    digest = digest_of(payload)
    bucket.put_digest(digest, payload)
    source = tmp_path / "resumed.bin"
    source.write_bytes(payload)

    stored = await storage.put_file(source, expected_digest=digest)

    assert stored.digest == digest
    assert bucket.upload_calls == []
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_the_presence_probe_does_not_read_the_source_when_absent(
    tmp_path: Path, monkeypatch
) -> None:
    """A first publication must not pay an extra pass over every file.

    The probe needs an md5 only to compare against one the bucket already has.
    Computing it before asking would read the whole corpus again for nothing --
    169.5 GB of local IO on APEX -- so the hash is a coroutine the probe awaits
    only after `exists` says yes.
    """
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    module = native_gcs_module()
    reads: list[Path] = []
    original = module._digest_and_md5_file

    def counted(path: Path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(module, "_digest_and_md5_file", counted)
    source = tmp_path / "fresh.bin"
    source.write_bytes(b"never seen before")

    await storage.put_file(source, expected_digest=digest_of(source.read_bytes()))

    assert reads == []


async def test_a_new_object_costs_exactly_one_extra_metadata_round_trip(
    tmp_path: Path,
) -> None:
    """What the probe charges on a first publication, counted rather than argued.

    The probe buys its saving with one `exists` call per object the adapter has
    not seen. On a corpus with nothing already stored that call always answers
    "no" and is pure overhead, so the number has to be exactly one -- a probe
    that cost two round-trips would be worse than the put-and-verify it
    replaced.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "fresh.bin"
    source.write_bytes(b"never stored before")

    await storage.put_file(source, expected_digest=digest_of(source.read_bytes()))

    operations = [operation for operation, _ in bucket.remote_calls]
    assert operations.count("exists") == 1
    assert operations.count("upload") == 1
    assert bucket.download_to_filename_calls == 0
    assert bucket.download_as_bytes_calls == 0


async def test_layered_uploads_run_in_parallel_within_the_pool(tmp_path: Path) -> None:
    """Many small objects go up together, and never more than the pool allows.

    The serial uploader moved the APEX corpus at ~7 MB/s on a gigabit link
    because it never had a second request outstanding. `delay_seconds` on the
    fake makes each call slow enough that a serial implementation cannot reach
    a high-water mark above one.
    """
    client = FakeStorageClient(delay_seconds=0.01)
    bucket = client.bucket(BUCKET)
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=8
    )
    tree = tmp_path / "many-small-objects"
    tree.mkdir()
    for index in range(40):
        (tree / f"object-{index:03d}.bin").write_bytes(f"payload {index}\n".encode())

    await storage.put_dir_layered(tree)

    assert bucket.max_active_operations > 1
    assert bucket.max_active_operations <= 8


async def test_a_pool_of_one_is_the_old_serial_behaviour(tmp_path: Path) -> None:
    """The escape hatch works, and proves the assertion above is not vacuous."""
    client = FakeStorageClient(delay_seconds=0.01)
    bucket = client.bucket(BUCKET)
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=1
    )
    tree = tmp_path / "serial-tree"
    tree.mkdir()
    for index in range(10):
        (tree / f"object-{index:02d}.bin").write_bytes(f"payload {index}\n".encode())

    await storage.put_dir_layered(tree)

    assert bucket.max_active_operations == 1


async def test_parallel_layering_returns_the_same_receipt_as_serial(
    tmp_path: Path,
) -> None:
    """Concurrency may not move the manifest digest or the byte count.

    The layer manifest is a function of the sorted walk, so the same tree has
    to produce the same digest at any pool size -- otherwise every publication
    receipt would depend on how fast the network happened to be. Nested
    directories and a duplicate payload are in the fixture on purpose: ordering
    and the created-vs-already-stored distinction are the two things a `gather`
    could plausibly break.
    """
    tree = tmp_path / "mixed-tree"
    (tree / "nested" / "deeper").mkdir(parents=True)
    (tree / "b.txt").write_bytes(b"beta\n")
    (tree / "a.txt").write_bytes(b"alpha\n")
    (tree / "nested" / "c.txt").write_bytes(b"gamma\n")
    (tree / "nested" / "deeper" / "d.txt").write_bytes(b"delta\n")
    # Same bytes as a.txt: exercises the dedup path under concurrency.
    (tree / "nested" / "duplicate.txt").write_bytes(b"alpha\n")

    receipts = []
    for pool in (1, 4, 32):
        client = FakeStorageClient()
        client.bucket(BUCKET).precondition_error = _precondition()
        storage = native_gcs_module().GcsStorage(
            BUCKET, project=PROJECT, client=client, upload_concurrency=pool
        )
        receipts.append(await storage.put_dir_layered(tree))

    assert len({receipt.digest for receipt in receipts}) == 1
    assert len({receipt.size_bytes for receipt in receipts}) == 1
    # Five files, one of them a duplicate: four distinct payloads are created.
    assert receipts[0].size_bytes == sum(
        len(payload) for payload in (b"alpha\n", b"beta\n", b"gamma\n", b"delta\n")
    )


async def test_upload_concurrency_is_exposed_as_opened() -> None:
    """A caller fans out by the bound the adapter was opened with."""
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=FakeStorageClient(), upload_concurrency=8
    )

    assert storage.upload_concurrency == 8


async def test_upload_concurrency_must_be_positive() -> None:
    client = FakeStorageClient()
    with pytest.raises(ValueError, match="upload_concurrency"):
        native_gcs_module().GcsStorage(
            BUCKET, project=PROJECT, client=client, upload_concurrency=0
        )


async def test_a_failure_mid_pool_cancels_its_siblings(tmp_path: Path) -> None:
    """A failed layered upload must stop, not keep writing.

    Under `asyncio.gather` the first exception reached the caller while every
    sibling ran on: measured on a 20-file tree at pool 8, the caller saw the
    failure and 19 more objects went on to upload afterwards. That is bytes on
    the wire and full local staging copies for a publication that has already
    aborted.
    """
    client = FakeStorageClient(delay_seconds=0.01)
    bucket = client.bucket(BUCKET)
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=4
    )
    tree = tmp_path / "failing-tree"
    tree.mkdir()
    for index in range(20):
        (tree / f"object-{index:02d}.bin").write_bytes(f"payload {index}\n".encode())

    module = native_gcs_module()
    original = module._copy_and_digest

    def explode(source: Path, target: Path):
        if source.name == "object-05.bin":
            raise OSError("simulated read failure")
        return original(source, target)

    module._copy_and_digest = explode
    try:
        # `OSError`, not an `ExceptionGroup`: callers catch domain exceptions,
        # so the group is unwrapped before it leaves the adapter.
        with pytest.raises(OSError, match="simulated read failure"):
            await storage.put_dir_layered(tree)
    finally:
        module._copy_and_digest = original

    # Let anything already dispatched to a worker thread finish. Cancellation
    # lands at await points, so a file whose staging copy was already running
    # still completes -- the guarantee is that no *new* work starts, not that
    # in-flight work is torn out mid-write.
    await asyncio.sleep(0.3)
    settled = len(bucket.objects)
    await asyncio.sleep(0.2)

    assert len(bucket.objects) == settled, "uploads were still starting after the abort"
    # Pool is 4 and the tree is 20 files. Under `gather` this reached 19,
    # because every sibling ran to completion after the caller had already been
    # told the tree failed. Under `TaskGroup` only the batch in flight when the
    # error landed can finish, so the count sits near the pool size.
    assert settled <= 8, f"{settled} of 20 objects uploaded after the abort"


async def test_a_conflict_refusal_reaches_the_caller_intact(tmp_path: Path) -> None:
    """The integrity refusal must not be softened by being wrapped.

    `_settle_from_metadata` raises `ValueError("existing object conflicts with
    digest ...")` -- the corruption check the probe-first design exists to
    preserve. It now travels inside an `ExceptionGroup`, so this pins that the
    message and the type both survive the wrapping.

    Worth stating what this does *not* claim, because the obvious stronger
    version is false: `TaskGroup` cancels siblings on the first error, so a
    transient failure elsewhere in the tree will cancel this check before it
    runs and the conflict will not be reported on that attempt. That is a
    better outcome than `gather`'s (which detected the conflict, discarded it,
    and kept uploading), and the conflict is found on the retry the aborted
    publication requires -- but it is a stopped run, not a diagnosed one.
    """
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.precondition_error = _precondition()
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=4
    )
    tree = tmp_path / "conflict-tree"
    tree.mkdir()
    corrupted = b"the bytes we are about to offer\n"
    (tree / "conflicting.bin").write_bytes(corrupted)
    for index in range(4):
        (tree / f"quiet-{index}.bin").write_bytes(f"quiet {index}\n".encode())
    # Someone else's bytes already under our key, same length so a size-only
    # check would wave it through.
    bucket.put_digest(digest_of(corrupted), b"different bytes, same length!\n")

    with pytest.raises(ValueError, match="conflicts with digest"):
        await storage.put_dir_layered(tree)


def test_fake_blob_delete_takes_the_real_parameters() -> None:
    """The fake refuses what the pinned client refuses, so a bad kwarg fails here."""
    import inspect

    from gcs_test_support import FakeBlob
    from google.cloud.storage import Blob

    real = list(inspect.signature(Blob.delete).parameters)
    assert list(inspect.signature(FakeBlob.delete).parameters) == real


async def test_an_upload_url_signs_one_put_of_the_exact_size_to_staging() -> None:
    """The client PUTs `staging/uploads/<name>`, never a content address it could
    poison, and the signed size header, which a PUT alone honours, fixes its length."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = native_gcs_module().GcsStorage(
        BUCKET,
        project=PROJECT,
        client=client,
        credentials=AdcLikeCredentials(valid=True),
        signing_service_account=SIGNING_ACCOUNT,
    )

    url = await storage.upload_url("abc-3", size=12, expires_seconds=5000)

    call = bucket.signed_calls[-1]
    assert call["key"] == "staging/uploads/abc-3"
    assert call["method"] == "PUT"
    assert call["headers"] == {"x-goog-content-length-range": "12,12"}
    assert _ttl_seconds(call["expiration"]) == 900
    assert "staging/uploads/abc-3" in url
    with pytest.raises(ValueError, match="letters, digits and dashes"):
        await storage.upload_url("../sha256/x", size=1)


async def test_a_staged_upload_publishes_to_its_digest_and_leaves_no_copy() -> None:
    """Bytes put in staging read back as written, then move to their content address."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    data = b"staged bytes\n"
    digest = digest_of(data)

    await storage.put_staged("s1-0", io.BytesIO(data), size=len(data))
    staged = storage.open_staged("s1-0")
    with staged.stream as stream:
        assert stream.read() == data
    md5 = base64.b64encode(hashlib.md5(data).digest()).decode()
    stored = await storage.publish_staged(
        "s1-0", version=staged.version, digest=digest, size=len(data), md5=md5
    )
    kept = "staging/uploads/s1-0" in bucket.objects
    await storage.drop_staged("s1-0", version=staged.version)

    assert stored.digest == digest
    assert bucket.objects[key_for(digest)].data == data
    # The copy outlives the publish, so a finalize that fails later can run again.
    assert kept and "staging/uploads/s1-0" not in bucket.objects
    with pytest.raises(FileNotFoundError):
        storage.open_staged("s1-0")
    with pytest.raises(CorruptObject):
        await storage.put_staged("s1-1", io.BytesIO(data), size=len(data) + 1)


async def test_a_staged_read_back_survives_a_transient_storage_error(
    monkeypatch,
) -> None:
    """One 503 or reset on the metadata read or on a range does not fail the read
    back: both are tried again, as every other read of the store is."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    data = b"staged bytes\n"
    await storage.put_staged("s1-0", io.BytesIO(data), size=len(data))
    bucket.failures["reload"] = [google_exception("ServiceUnavailable", "try again")]
    bucket.failures["download"] = [_connection_reset(), _read_timeout()]

    with storage.open_staged("s1-0").stream as stream:
        read = stream.read()

    assert read == data
    assert bucket.failures == {"reload": [], "download": []}


async def test_a_streamed_upload_retries_a_token_refresh_that_loses_the_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR 846): a stream over 2 MiB is read once, so its upload is never
    retried; an expired token's refresh is retried before the upload starts."""
    import io

    from gcs_test_support import FakeBlob
    from google.auth.exceptions import TransportError

    class FlakyRefresh(AdcLikeCredentials):
        """Expired credentials whose first refresh loses its route."""

        def refresh(self, request: object) -> None:
            """Raises on the first call, then refreshes as ADC does."""
            if not self.refresh_requests:
                self.refresh_requests.append(request)
                raise TransportError("No route to host")
            super().refresh(request)

    credentials = FlakyRefresh(valid=False)
    upload = FakeBlob.upload_from_file

    def refreshing_upload(self, file_obj, **kwargs):
        """google-cloud refreshes an expired token inside the upload itself."""
        if not credentials.valid:
            credentials.refresh(object())
        return upload(self, file_obj, **kwargs)

    monkeypatch.setattr(FakeBlob, "upload_from_file", refreshing_upload)
    client = FakeStorageClient()
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, credentials=credentials
    )
    data = b"x" * (3 * 1024 * 1024)

    stored = await storage.put_stream(io.BytesIO(data), size=len(data))

    assert stored.digest == digest_of(data)
    assert client.bucket(BUCKET).bytes_for(stored.digest) == data


def _metadata_refresh_failure() -> RefreshError:
    """What compute-engine credentials raise when the metadata server is unreachable."""
    from google.auth.exceptions import TransportError

    try:
        try:
            raise TransportError("No route to host")
        except TransportError as caught:
            raise RefreshError(caught) from caught
    except RefreshError as wrapped:
        return wrapped


async def test_a_metadata_refresh_failure_on_gce_is_retried_and_transient() -> None:
    """Review (PR 846): google-auth's compute credentials wrap the transport failure in
    RefreshError, so the VM's outage was neither retried nor answered with a 503."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = gcs_storage(client, BUCKET)
    stored = await storage.put_bytes(b"task bundle bytes")
    bucket.failures["reload"] = [_metadata_refresh_failure()]

    assert await storage.get_prefix(stored.digest, 4) == b"task"
    assert storage.is_transient(_metadata_refresh_failure())
    assert not storage.is_transient(RefreshError("invalid_grant"))


async def test_two_hundred_overlapping_calls_reach_the_provider_at_once() -> None:
    """The adapter admits as many concurrent calls as its connection pool holds."""
    storage = gcs_storage(FakeStorageClient())
    calls = 200
    arrived = threading.Barrier(calls, timeout=5)

    def provider_call() -> None:
        """Block until every call is inside the provider at the same time."""
        arrived.wait()

    await asyncio.gather(*(storage._call(provider_call) for _ in range(calls)))


async def test_blocking_calls_see_the_callers_context_variables() -> None:
    """The shared blocking pool carries context variables as `to_thread` did."""
    import contextvars

    from ge_core.storage_stream import run_blocking

    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker")
    marker.set("request-7")

    assert await run_blocking(marker.get) == "request-7"


class PresenceBatchTransport(requests.Session):
    """Answer the real SDK's multipart wire requests without a cloud bucket."""

    def __init__(
        self, *, statuses=None, omit=None, sizes=None, generations=None
    ) -> None:
        """Use per-key statuses, optional size fields and an optional missing reply."""
        super().__init__()
        self.statuses = statuses or {}
        self.omit = omit
        self.sizes = sizes
        self.generations = generations
        self.batches: list[list[str]] = []

    def send(self, request, **kwargs):
        """Record exact metadata requests and return a multipart response."""
        assert request.method == "POST"
        assert urlsplit(request.url).path == "/batch/storage/v1"
        content_type = request.headers["Content-Type"]
        body = request.body
        if isinstance(body, str):
            body = body.encode()
        envelope = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + body
        )
        keys = []
        parts = []
        for part in envelope.iter_parts():
            request_line = part.get_payload(decode=True).splitlines()[0].decode()
            method, target, _ = request_line.split()
            assert method == "GET"
            url = urlsplit(target)
            fields = "name" if self.sizes is None else "name,size"
            if self.generations is not None:
                fields = "name,size,generation"
            query = parse_qs(url.query)
            assert query["fields"] == [fields]
            assert "alt" not in query
            key = unquote(url.path.split("/o/", 1)[1])
            keys.append(key)
            if key == self.omit:
                continue
            outcomes = self.statuses.get(key, [])
            status = outcomes.pop(0) if outcomes else HTTPStatus.OK
            payload = {"name": key} if status == 200 else {"error": {"message": key}}
            if status == 200 and self.sizes is not None and key in self.sizes:
                payload["size"] = self.sizes[key]
            if (
                status == 200
                and self.generations is not None
                and key in self.generations
            ):
                payload["generation"] = self.generations[key]
            parts.extend(
                (
                    "--presence-boundary",
                    "Content-Type: application/http",
                    f"Content-ID: response-{part['Content-ID']}",
                    "",
                    f"HTTP/1.1 {status} {HTTPStatus(status).phrase}",
                    "Content-Type: application/json",
                    "",
                    json.dumps(payload),
                )
            )
        self.batches.append(keys)
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response.headers["Content-Type"] = "multipart/mixed; boundary=presence-boundary"
        response._content = "\r\n".join([*parts, "--presence-boundary--", ""]).encode()
        return response


def _presence_store(transport: PresenceBatchTransport):
    """Build the adapter using the real SDK with an isolated HTTP transport."""
    client = Client(
        project=PROJECT, credentials=AnonymousCredentials(), _http=transport
    )
    return native_gcs_module().GcsStorage(BUCKET, project=PROJECT, client=client)


def _presence_digests() -> list[str]:
    """Generate more digests than one provider request can carry."""
    return [digest_of(str(index).encode()) for index in range(102)]


async def test_object_generations_checks_exact_live_metadata() -> None:
    """Return valid generations for the expected keys and sizes without a media read."""
    digests = _presence_digests()
    sizes = dict.fromkeys(digests, 8)
    keys = [key_for(digest) for digest in digests]
    generations = dict.fromkeys(keys, "42")
    transport = PresenceBatchTransport(
        sizes=dict.fromkeys(keys, "8"), generations=generations
    )
    adapter = _presence_store(transport)
    assert await adapter.object_generations(sizes) == dict.fromkeys(digests, 42)
    assert transport.batches == [keys[:100], keys[100:]]
    generations[keys[-1]] = "0"
    with pytest.raises(OSError, match="generation"):
        await adapter.object_generations(sizes)


@pytest.mark.parametrize("damage", ["missing", "wrong-size"])
async def test_object_generations_refuses_an_unconfirmed_inventory(damage: str) -> None:
    """An absent or wrong-sized object in the last batch invalidates the inventory."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    sizes = dict.fromkeys(keys, "8")
    statuses = {}
    if damage == "missing":
        statuses[keys[-1]] = [HTTPStatus.NOT_FOUND]
    else:
        sizes[keys[-1]] = "9"
    transport = PresenceBatchTransport(
        sizes=sizes, generations=dict.fromkeys(keys, "42"), statuses=statuses
    )

    assert (
        await _presence_store(transport).object_generations(dict.fromkeys(digests, 8))
        is None
    )
    assert transport.batches == [keys[:100], keys[100:]]


async def test_object_generations_retries_a_provider_error_like_all_exist() -> None:
    """A 503 retries its batch, as the presence check does, and the lookup completes."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    transport = PresenceBatchTransport(
        sizes=dict.fromkeys(keys, "8"),
        generations=dict.fromkeys(keys, "42"),
        statuses={keys[-1]: [503]},
    )

    found = await _presence_store(transport).object_generations(
        dict.fromkeys(digests, 8)
    )

    assert found == dict.fromkeys(digests, 42)
    assert transport.batches == [keys[:100], keys[100:], keys[100:]]


async def test_repeated_cancel_waits_for_the_generation_lookup_in_flight() -> None:
    """No cancel returns while a metadata request is still running."""
    adapter = _presence_store(PresenceBatchTransport())
    running, release = threading.Event(), threading.Event()
    finished: list[bool] = []

    def batch(*_args: object, **_kwargs: object) -> dict[str, int]:
        """Hold the metadata request until the test lets it end."""
        running.set()
        assert release.wait(timeout=10)
        finished.append(True)
        return {}

    with patch.object(adapter, "_object_metadata_batch", side_effect=batch):
        task = asyncio.create_task(adapter.object_generations({digest_of(b"a"): 1}))
        try:
            assert await asyncio.to_thread(running.wait, 5)
            for _ in range(2):
                task.cancel()
                done, _pending = await asyncio.wait({task}, timeout=0.2)
                assert not done, "returned while the metadata request was running"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished == [True]
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("status", "error", "attempts"),
    [
        (HTTPStatus.FORBIDDEN, Forbidden, 1),
        (HTTPStatus.SERVICE_UNAVAILABLE, ServiceUnavailable, 4),
    ],
)
async def test_object_generations_propagates_a_failed_batch_with_an_absence(
    status, error, attempts
) -> None:
    """A missing object cannot mask a provider failure that outlasts its retries."""
    digests = _presence_digests()[:2]
    missing, failed = map(key_for, digests)
    transport = PresenceBatchTransport(
        sizes={},
        generations={},
        statuses={
            missing: [HTTPStatus.NOT_FOUND] * attempts,
            failed: [status] * attempts,
        },
    )
    with pytest.raises(error):
        await _presence_store(transport).object_generations(dict.fromkeys(digests, 8))
    assert transport.batches == [[missing, failed]] * attempts


def test_generation_reader_verifies_a_good_object_pinned_on_every_range() -> None:
    """A complete read verifies, one generation-pinned raw attempt per range."""
    payload = b"abcdefgh"
    adapter = _presence_store(PresenceBatchTransport())
    with patch(
        "google.cloud.storage.Blob.download_as_bytes",
        side_effect=[b"abc", b"def", b"gh"],
    ) as download:
        drain(
            adapter.open_generation_reader(
                digest_of(payload),
                expected_size=len(payload),
                generation=42,
                chunk_bytes=3,
            )
        )
    calls = [call.kwargs for call in download.call_args_list]
    assert [(call["start"], call["end"]) for call in calls] == [(0, 2), (3, 5), (6, 7)]
    assert [call["if_generation_match"] for call in calls] == [42, 42, 42]
    assert [call["timeout"] for call in calls] == [30.0, 30.0, 30.0]
    assert all(call["raw_download"] and call["retry"] is None for call in calls)


def test_generation_reader_refuses_precondition_failure_without_retry() -> None:
    """A replacement in the middle of a verified read cannot yield a proof."""
    payload = b"abcdef"
    adapter = _presence_store(PresenceBatchTransport())
    with (
        patch(
            "google.cloud.storage.Blob.download_as_bytes",
            side_effect=[b"abc", _precondition()],
        ) as download,
        pytest.raises(CorruptObject, match="generation"),
    ):
        drain(
            adapter.open_generation_reader(
                digest_of(payload),
                expected_size=len(payload),
                generation=42,
                chunk_bytes=3,
            )
        )
    assert download.call_count == 2
    assert all(
        call.kwargs["if_generation_match"] == 42 for call in download.call_args_list
    )
    assert all(call.kwargs["raw_download"] for call in download.call_args_list)
    assert all(call.kwargs["retry"] is None for call in download.call_args_list)


@pytest.mark.parametrize("missing", [False, True])
async def test_all_exist_batches_the_exact_keys_and_checks_the_last_group(
    missing: bool,
) -> None:
    """A 404 in the final group makes the entire declared set absent."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    transport = PresenceBatchTransport(statuses={keys[-1]: [404]} if missing else {})
    store = _presence_store(transport)

    assert await store.all_exist(digests) is (not missing)
    assert transport.batches == [keys[:100], keys[100:]]


@pytest.mark.parametrize(
    ("last_size", "last_expected_size", "matches"),
    [("0", 0, True), ("1", 0, False), ("4", 5, False)],
)
async def test_all_exist_compares_sizes_in_the_final_metadata_batch(
    last_size: str, last_expected_size: int, matches: bool
) -> None:
    """Final-batch metadata must match each expected byte count."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    sizes = dict.fromkeys(keys[:-1], "5")
    sizes[keys[-1]] = last_size
    expected = dict.fromkeys(digests[:-1], 5)
    expected[digests[-1]] = last_expected_size
    transport = PresenceBatchTransport(sizes=sizes)

    assert (
        await _presence_store(transport).all_exist(digests, expected_sizes=expected)
        is matches
    )
    assert transport.batches == [keys[:100], keys[100:]]


@pytest.mark.parametrize("provider_size", [None, "-1", 0, "0.0", "unknown"])
async def test_all_exist_requires_valid_size_metadata(provider_size: object) -> None:
    """Reject malformed provider sizes before confirming object presence."""
    digest = digest_of(b"unconfirmed")
    sizes = {} if provider_size is None else {key_for(digest): provider_size}
    transport = PresenceBatchTransport(sizes=sizes)

    with pytest.raises(OSError, match="size"):
        await _presence_store(transport).all_exist([digest], expected_sizes={digest: 0})


async def test_all_exist_rejects_a_short_batch_response() -> None:
    """A successful outer response with an omitted part is inconclusive."""
    digest = digest_of(b"omitted")
    transport = PresenceBatchTransport(omit=key_for(digest))

    with pytest.raises(OSError, match="batch"):
        await _presence_store(transport).all_exist([digest, digest_of(b"present")])


async def test_all_exist_propagates_provider_denials() -> None:
    """A forbidden subrequest is a provider error and receives no retry."""
    digest = digest_of(b"forbidden")
    key = key_for(digest)
    transport = PresenceBatchTransport(statuses={key: [403]})

    with pytest.raises(Forbidden):
        await _presence_store(transport).all_exist([digest])

    assert transport.batches == [[key]]


async def test_all_exist_retries_the_entire_group_after_a_provider_error() -> None:
    """A 503 followed by a missing key refuses without partial reuse."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    transport = PresenceBatchTransport(statuses={keys[-1]: [503], keys[-2]: [200, 404]})

    assert not await _presence_store(transport).all_exist(digests)
    assert transport.batches == [keys[:100], keys[100:], keys[100:]]


async def test_all_exist_bypasses_storage_for_an_empty_set() -> None:
    """There are no metadata requests for an empty manifest."""
    transport = PresenceBatchTransport()

    assert await _presence_store(transport).all_exist([])
    assert transport.batches == []


async def test_all_exist_refuses_a_confirmed_absence_despite_another_error() -> None:
    """A mixed result with a missing digest still refuses in the first batch."""
    digests = [digest_of(b"unavailable"), digest_of(b"absent")]
    keys = [key_for(digest) for digest in digests]
    transport = PresenceBatchTransport(statuses={keys[0]: [503], keys[1]: [404]})

    assert not await _presence_store(transport).all_exist(digests)
    assert transport.batches == [keys]


async def test_bytes_read_counts_each_cas_payload_once_at_its_leaf_read(
    tmp_path: Path,
) -> None:
    """Every read path counts the payload it received, and a composed read (layered
    materialise, tarball extract, range and stream reads) counts its leaves once."""
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    payload = b"leading and trailing bytes"
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.txt").write_bytes(b"alpha")
    (tree / "sub" / "b.txt").write_bytes(b"bravo!")
    stored = await storage.put_bytes(payload)
    layered = await storage.put_dir_layered(tree)
    archive = await storage.put_bytes(LocalFileStorage.archive_dir(tree))
    manifest_size = await storage.stat(layered.digest)
    generation = client.bucket(BUCKET).objects[key_for(stored.digest)].generation
    reads = [
        (storage.get_bytes(stored.digest), len(payload)),
        (storage.get_bytes(stored.digest), len(payload)),
        (storage.get_prefix(stored.digest, 7), 7),
        (asyncio.to_thread(storage.read_range, stored.digest, 3, 9), 7),
        (
            asyncio.to_thread(
                drain,
                storage.open_reader(
                    stored.digest, expected_size=len(payload), chunk_bytes=5
                ),
            ),
            len(payload),
        ),
        (
            asyncio.to_thread(
                drain,
                storage.open_generation_reader(
                    stored.digest,
                    expected_size=len(payload),
                    generation=generation,
                    chunk_bytes=4,
                ),
            ),
            len(payload),
        ),
        (storage.materialise_dir(layered.digest, tmp_path / "m"), manifest_size + 11),
        (storage.extract_dir(archive.digest, tmp_path / "x"), archive.size_bytes),
    ]

    assert storage.bytes_read == 0
    for read, size in reads:
        before = storage.bytes_read
        await read
        assert storage.bytes_read - before == size


async def test_bytes_read_counts_a_payload_that_then_fails_its_digest() -> None:
    """The store delivered the bytes, so they count; never the request framing."""
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    stored = await storage.put_bytes(b"native google storage bytes")
    client.bucket(BUCKET).objects[key_for(stored.digest)].data = b"corrupt"

    with pytest.raises(ValueError):
        await storage.get_bytes(stored.digest)

    assert storage.bytes_read == len(b"corrupt")


async def test_bytes_read_leaves_staged_upload_reads_out() -> None:
    """Reading back a staged upload is not a CAS read, so the counter stays zero."""
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    data = b"staged bytes\n"
    await storage.put_staged("s1-0", io.BytesIO(data), size=len(data))

    with storage.open_staged("s1-0").stream as stream:
        assert stream.read() == data

    assert storage.bytes_read == 0


async def test_bytes_read_sums_concurrent_reads_exactly() -> None:
    """Reads finish on worker threads and the loop at once; none is lost."""
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    payload = bytes(range(256)) * 4
    stored = await storage.put_bytes(payload)

    def ranges() -> None:
        """Read the object one byte at a time from a worker thread."""
        for offset in range(len(payload)):
            storage.read_range(stored.digest, offset, offset)

    await asyncio.gather(
        *(asyncio.to_thread(ranges) for _ in range(4)),
        *(storage.get_bytes(stored.digest) for _ in range(8)),
    )

    assert storage.bytes_read == 12 * len(payload)


@pytest.mark.parametrize(("read", "size"), [("get_bytes", 23), ("get_prefix", 9)])
async def test_bytes_read_counts_a_download_whose_caller_was_cancelled(
    read: str, size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel while the download thread runs propagates, and the bytes that thread
    then receives still count."""
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    stored = await storage.put_bytes(b"cancelled but delivered")
    started, release, counted = threading.Event(), threading.Event(), threading.Event()
    download, count = FakeBlob.download_as_bytes, storage._count_read

    def blocked(blob: FakeBlob, **kwargs: object) -> bytes:
        """Hold the download until its caller has been cancelled."""
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("download was never released")
        return download(blob, **kwargs)

    def counting(received: int) -> None:
        """Count as the adapter does, then say so."""
        count(received)
        counted.set()

    monkeypatch.setattr(FakeBlob, "download_as_bytes", blocked)
    monkeypatch.setattr(storage, "_count_read", counting)
    args = (stored.digest,) if read == "get_bytes" else (stored.digest, size)
    pending = asyncio.create_task(getattr(storage, read)(*args))
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    release.set()

    assert await asyncio.to_thread(counted.wait, 5)
    assert storage.bytes_read == size


@pytest.mark.parametrize("opened", [True, False])
async def test_a_cancelled_file_download_counts_its_bytes_and_leaves_no_file(
    opened: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel during a blocked write, before or after the file opens, waits for the
    write: the bytes count, the cancel propagates and no file is left."""
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    payload = b"a blob downloaded to disk"
    stored = await storage.put_bytes(payload)
    started, release, complete = threading.Event(), threading.Event(), threading.Event()

    def hold() -> None:
        """Say the write has begun, then wait for the caller's cancel."""
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("download was never released")

    def blocked(blob: FakeBlob, filename: str, **kwargs: object) -> None:
        """Write *filename* in two parts, held before the open or between parts."""
        data = blob._download("download_to_filename", dict(kwargs))
        try:
            if not opened:
                hold()
            with open(filename, "wb") as handle:
                handle.write(data[:5])
                if opened:
                    hold()
                handle.write(data[5:])
        finally:
            complete.set()

    monkeypatch.setattr(FakeBlob, "download_to_filename", blocked)
    target = tmp_path / "blob"
    pending = asyncio.create_task(storage._download_file(stored.digest, target))
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    await asyncio.sleep(0)  # the cancel reaches the call before the write resumes
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await asyncio.to_thread(complete.wait, 5)

    assert storage.bytes_read == len(payload)
    assert not target.exists()


async def test_archive_overlay_keeps_the_source_unchanged(tmp_path: Path) -> None:
    """The streamed archive substitutes a declaration without creating a second tree."""
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    source = tmp_path / "source"
    source.mkdir()
    (source / "task.toml").write_bytes(b"original")
    (source / "other").write_bytes(b"keep")
    stored = await storage.put_dir(
        source, overrides={"task.toml": b"stored declaration"}
    )
    target = tmp_path / "download"
    await storage.extract_dir(stored.digest, target)
    assert (target / "task.toml").read_bytes() == b"stored declaration"
    assert (target / "other").read_bytes() == b"keep"
    assert (source / "task.toml").read_bytes() == b"original"


async def test_counted_byte_writes_charge_only_the_winner() -> None:
    """A single-flight follower and a later duplicate both reuse the same object."""
    client = FakeStorageClient(delay_seconds=0.01)
    storage = gcs_storage(client, BUCKET)
    payload = b"shared task declaration"
    writes = await asyncio.gather(
        *(storage.put_bytes(payload, newly_stored=True) for _ in range(2))
    )
    assert sorted(row.size_bytes for row in writes) == [0, len(payload)]
    assert (await storage.put_bytes(payload, newly_stored=True)).size_bytes == 0
    assert (await storage.put_bytes(payload)).size_bytes == len(payload)


async def test_surviving_writer_counts_a_shared_cloud_upload() -> None:
    """The cancelled initiator cannot consume the creation result."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.block_uploads = True
    storage = gcs_storage(client, BUCKET)
    payload = b"joined"
    first = asyncio.create_task(storage.put_bytes(payload, newly_stored=True))
    try:
        assert await asyncio.to_thread(bucket.block_started.wait, 0.8)
        second = asyncio.create_task(storage.put_bytes(payload, newly_stored=True))
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    finally:
        bucket.block_release.set()
    assert (await second).size_bytes == len(payload)
    assert (await storage.put_bytes(payload, newly_stored=True)).size_bytes == 0
    assert len(bucket.upload_calls) == 1


async def test_counted_follower_of_a_full_size_upload_gets_the_creation() -> None:
    """Only the waiter requesting new bytes claims them."""
    client = FakeStorageClient(delay_seconds=0.01)
    storage = gcs_storage(client, BUCKET)
    data = b"new file"
    regular, first, second = await asyncio.gather(
        storage.put_bytes(data),
        storage.put_bytes(data, newly_stored=True),
        storage.put_bytes(data, newly_stored=True),
    )
    assert regular.size_bytes == len(data)
    assert sorted([first.size_bytes, second.size_bytes]) == [0, len(data)]
    assert len(client.bucket(BUCKET).upload_calls) == 1


@pytest.mark.parametrize("limit", [1, 4])
async def test_standalone_and_layered_files_share_upload_slots(
    tmp_path: Path, limit: int
) -> None:
    """A layered tree and standalone files on one adapter share the configured limit."""
    client = FakeStorageClient(delay_seconds=0.005)
    storage = native_gcs_module().GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=limit
    )
    tree = tmp_path / "tree"
    tree.mkdir()
    files = []
    for index in range(8):
        (tree / str(index)).write_bytes(bytes([index]))
        source = tmp_path / str(index)
        payload = bytes([index + 8])
        source.write_bytes(payload)
        files.append((source, digest_of(payload)))
    async with asyncio.timeout(3):
        await asyncio.gather(
            storage.put_dir_layered(tree),
            storage.put_bytes(b"dataset manifest"),
            *(storage.put_file(path, expected_digest=digest) for path, digest in files),
        )
    assert client.bucket(BUCKET).max_active_operations <= limit


async def test_cancelled_layer_leaves_creation_credit_for_the_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the surviving directory writer counts the shared file."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.block_uploads = True
    storage = gcs_storage(client, BUCKET)
    payload = b"shared layered file"
    (tmp_path / "file").write_bytes(payload)
    joined = asyncio.Event()
    create = storage._uploads.create

    async def mark_join(digest, operation, **kwargs):
        """Signal when the second writer reaches the shared file transfer."""
        if bucket.block_started.is_set() and digest == digest_of(payload):
            joined.set()
        return await create(digest, operation, **kwargs)

    monkeypatch.setattr(storage._uploads, "create", mark_join)
    async with asyncio.timeout(3):
        first = asyncio.create_task(storage.put_dir_layered(tmp_path))
        try:
            assert await asyncio.to_thread(bucket.block_started.wait, 0.8)
            second = asyncio.create_task(storage.put_dir_layered(tmp_path))
            await joined.wait()
            first.cancel()
            await asyncio.sleep(0)
        finally:
            bucket.block_release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        receipt = await second
    assert receipt.size_bytes == len(payload)
    assert len(bucket.upload_calls) == 2  # One file and one layer manifest.


async def test_partial_inventory_distinguishes_absent_from_corrupt() -> None:
    """A missing key must not hide the healthy members of its batch."""
    digests = _presence_digests()
    keys = [key_for(digest) for digest in digests]
    sizes = dict.fromkeys(keys, "8")
    transport = PresenceBatchTransport(
        sizes=sizes,
        generations=dict.fromkeys(keys, "42"),
        statuses={keys[0]: [HTTPStatus.NOT_FOUND]},
    )
    storage = _presence_store(transport)
    expected = dict.fromkeys(digests, 8)
    assert await storage.available_generations(expected) == dict.fromkeys(
        digests[1:], 42
    )
    assert transport.batches == [keys[:100], keys[100:]]
    sizes[keys[-1]] = "9"
    with pytest.raises(CorruptObject):
        await storage.available_generations(expected)


async def test_receipts_follow_the_uploading_context_and_layer_workers(
    tmp_path: Path,
) -> None:
    """Deduplicated writers report actual size to their own inventory."""
    client = FakeStorageClient()
    client.bucket(BUCKET).precondition_error = _precondition()
    storage = native_gcs_module().GcsStorage(BUCKET, project=PROJECT, client=client)
    path = tmp_path / "data"
    path.write_bytes(b"shared")
    seen: list[tuple[str, int]] = []

    async def record(digest: str, size: int) -> None:
        """Capture object acknowledgements from a single publisher."""
        seen.append((digest, size))

    async def tracked() -> str:
        """Share a store with a separate, untracked task."""
        with storage.upload_receipts(record):
            await storage.put_file(path, expected_digest=digest_of(b"shared"))
            await storage.put_bytes(b"shared", newly_stored=True)
            return (await storage.put_dir_layered(tmp_path)).digest

    layer, _ = await asyncio.gather(tracked(), storage.put_bytes(b"other"))
    await storage.put_bytes(b"after")
    assert seen[:3] == [(digest_of(b"shared"), 6)] * 3
    assert len(seen) == 4
    assert seen[-1][0] == layer


async def test_inventory_takes_over_retries_only_inside_upload_context() -> None:
    """An executor attempt consumes one request even when the SDK can retry."""
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    bucket.failures["upload"] = [_read_timeout(), _read_timeout()]
    storage = gcs_storage(client, BUCKET)
    with storage.single_attempt(), pytest.raises(requests.exceptions.ReadTimeout):
        await storage.put_bytes(b"dataset")
    assert len(bucket.upload_calls) == 1
    await storage.put_bytes(b"standalone")
    assert len(bucket.upload_calls) == 3


async def test_cancel_during_file_hash_waits_before_source_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled transfer still owns its scratch path until hashing finishes."""
    storage = gcs_storage(FakeStorageClient(), BUCKET)
    path = tmp_path / "stage"
    path.write_bytes(b"x")
    start = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    module = native_gcs_module()
    real = module._digest_file

    def blocked(source):
        """Hold the checksum worker after it has picked up the private path."""
        loop.call_soon_threadsafe(start.set)
        assert release.wait(1)
        return real(source)

    monkeypatch.setattr(module, "_digest_file", blocked)
    task = asyncio.create_task(storage.put_file(path, expected_digest=digest_of(b"x")))
    try:
        async with asyncio.timeout(0.8):
            await start.wait()
            task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            drained = not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert drained


@pytest.mark.parametrize("registered_first", [True, False])
async def test_same_key_writers_keep_distinct_retry_budgets(
    monkeypatch: pytest.MonkeyPatch,
    registered_first: bool,
) -> None:
    """The first caller cannot impose its retry policy on another context."""
    client = FakeStorageClient()
    storage = gcs_storage(client, BUCKET)
    bucket = client.bucket(BUCKET)
    bucket.failures["upload"] = [_read_timeout(), _read_timeout()]
    entered = {True: asyncio.Event(), False: asyncio.Event()}
    release = {True: asyncio.Event(), False: asyncio.Event()}
    upload = storage._upload_bytes

    async def blocked(*args):
        """Hold each writer's own upload until the test releases it."""
        single = storage._single_attempt.get()
        entered[single].set()
        await release[single].wait()
        return await upload(*args)

    monkeypatch.setattr(storage, "_upload_bytes", blocked)

    async def write(registered):
        """Only the registered caller delegates retries to the executor."""
        if registered:
            with storage.single_attempt():
                return await storage.put_bytes(b"shared")
        return await storage.put_bytes(b"shared")

    async with asyncio.timeout(0.8):
        first = asyncio.create_task(write(registered_first))
        await entered[registered_first].wait()
        second = asyncio.create_task(write(not registered_first))
        await entered[not registered_first].wait()
        registered, ordinary = (first, second) if registered_first else (second, first)
        # The registered writer ends first: thread order must not pick who fails.
        release[True].set()
        # Review (local), shown invalid: a failed check below leaves the timeout block
        # at once and is reported as itself, so no try/finally is needed.
        with pytest.raises(requests.exceptions.ReadTimeout):
            await registered
        assert len(bucket.upload_calls) == 1
        release[False].set()
        assert (await ordinary).digest == digest_of(b"shared")
    assert len(bucket.upload_calls) == 3


@pytest.mark.parametrize("code", [errno.ENETUNREACH, errno.EHOSTUNREACH])
def test_route_errors_and_wrappers_are_transient(code: int) -> None:
    """Replay the two route failures observed on the publishing worker."""
    from google.api_core.exceptions import RetryError

    storage = gcs_storage(FakeStorageClient())
    unreachable = OSError(code, "no route")
    assert storage.is_transient(unreachable)
    assert storage.is_transient(RetryError("SDK", unreachable))
    refresh = RefreshError("transport")
    refresh.__cause__ = unreachable
    assert storage.is_transient(refresh)
    assert not storage.is_transient(RetryError("SDK", Forbidden("denied")))
    assert not storage.is_transient(CorruptObject("wrong size"))
    assert not storage.is_transient(PermissionError("denied"))
    assert not storage.is_transient(requests.exceptions.SSLError("invalid certificate"))
    assert storage.is_transient(
        requests.exceptions.SSLError("EOF occurred in violation of protocol")
    )


@pytest.mark.parametrize("limit", [1, 4])
async def test_adapter_shrinks_on_retry_and_recovers_gradually(
    monkeypatch: pytest.MonkeyPatch, limit: int, tmp_path: Path
) -> None:
    """Layered and ordinary writes share one adaptive budget and error history."""
    module = native_gcs_module()
    client = FakeStorageClient()
    bucket = client.bucket(BUCKET)
    storage = module.GcsStorage(
        BUCKET, project=PROJECT, client=client, upload_concurrency=limit
    )
    now = 0.0
    monkeypatch.setattr(storage._object_uploads, "_clock", lambda: now)
    bucket.failures["upload"] = [
        OSError(errno.ENETUNREACH, "route"),
        OSError(errno.EHOSTUNREACH, "host"),
    ]
    await storage.put_bytes(b"first")
    assert storage.upload_stats.limit == max(1, limit // 2)
    assert storage.upload_stats.retries == 2
    assert storage.upload_stats.transient_errors == 2
    assert storage.upload_stats.last_error == "OSError"
    assert storage.upload_concurrency == limit
    bucket.failures["upload"] = [
        google_exception("TooManyRequests", "slow down"),
        ServiceUnavailable("retry"),
    ]
    (tmp_path / "file").write_bytes(b"second")
    await storage.put_dir_layered(tmp_path)
    assert storage.upload_stats.limit == 1
    now += 1.0
    for _ in range(10):
        await storage.put_bytes(b"first")
    assert storage.upload_stats.limit == 1
    for index in range(1, 6):
        for item in range(8):
            await storage.put_bytes(f"{index}-{item}".encode())
        assert storage.upload_stats.limit == min(limit, index + 1)
        now += 1.0
    assert storage.upload_stats.bytes_per_second > 0
    assert storage.upload_stats.in_flight == 0


async def test_shrink_drains_outstanding_and_cancellation_releases_slots() -> None:
    """Hold existing writers through a cut and cancel a queued and active writer."""
    from ge_core.adapters.gcs_upload_window import UploadWindow

    window = UploadWindow(4)
    entered = []
    release = [asyncio.Event() for _ in range(6)]

    async def hold(index: int) -> None:
        """Keep a slot until the test releases its owner."""
        async with window.slot():
            entered.append(index)
            await release[index].wait()

    async with asyncio.timeout(2):
        owners = [asyncio.create_task(hold(i)) for i in range(4)]
        await asyncio.sleep(0)
        assert len(entered) == 4
        window.failure(ConnectionError(), retrying=False)
        window.failure(ConnectionError(), retrying=False)
        assert window.stats.limit == 2 and window.stats.in_flight == 4
        queued = [asyncio.create_task(hold(i)) for i in (4, 5)]
        await asyncio.sleep(0)
        queued[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued[0]
        for i in (0, 1):
            release[i].set()
            await owners[i]
        await asyncio.sleep(0)
        assert len(entered) == 4
        owners[2].cancel()
        with pytest.raises(asyncio.CancelledError):
            await owners[2]
        await asyncio.sleep(0)
        assert entered[-1] == 5 and window.stats.in_flight == 2
        release[3].set()
        release[5].set()
        await asyncio.gather(owners[3], queued[1])
        assert window.stats.in_flight == 0
