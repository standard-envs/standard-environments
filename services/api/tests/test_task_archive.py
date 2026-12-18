"""Authorized downloads of immutable task archives."""

from __future__ import annotations

import io
import json
import random
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import Message

from ge_api.deps import get_current_user, get_object_storage, get_session
from ge_api.main import create_app
from ge_api.routers import tasks
from ge_api.routers.tasks import download_task_archive
from ge_api.schemas import CredentialProvenanceRead
from ge_api.services import launch_admission, launch_gate, transfer_metering
from ge_api.services.task_archive import _blob_chunks
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.identity import BillingPlan, Principal, Role
from ge_core.ports.storage import ObjectStorage
from ge_core.storage_stream import CorruptObject, VerifyingReader

_TASK_ID = UUID("eaa8e795-7d16-4670-99c9-a1c378b141aa")
_MEMBER_BYTES = {
    "assets/binary.dat": b"\x00\xff\x80\x01",
    "run.sh": b"#!/bin/sh\nexit 0\n",
}


@pytest.fixture
def archives(monkeypatch):
    """Wire the real app to an owner and a query/storage double."""
    app = create_app()
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.one_or_none.return_value = None
    monkeypatch.setattr(transfer_metering, "_record_best_effort", AsyncMock())
    storage = MagicMock(spec=ObjectStorage)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_object_storage] = lambda: storage
    return app, session, storage


def _layered() -> tuple[str, dict[str, bytes]]:
    """Build a canonical manifest with a directory and distinct file modes."""
    entries = [LayerEntry("assets", directory=True)]
    objects = {}
    for path, data in _MEMBER_BYTES.items():
        digest = digest_bytes(data)
        objects[digest] = data
        mode = 0o755 if path == "run.sh" else 0o644
        entries.append(LayerEntry(path, digest=digest, size=len(data), mode=mode))
    manifest = encode_layer_manifest(entries)
    address = digest_bytes(manifest)
    return address, {**objects, address: manifest}


def _mock_objects(session, storage, archive_digest: str, objects: dict[str, bytes]):
    """Serve CAS ranges through a real verifying reader and track open readers."""
    session.scalar.return_value = SimpleNamespace(archive_digest=archive_digest)
    readers = {}

    async def prefix(digest, size):
        """Require DB release even before the format probe."""
        session.close.assert_awaited_once()
        if digest not in objects:
            raise FileNotFoundError(digest)
        return objects[digest][:size]

    def open_reader(digest, *, expected_size):
        """Verify each object with its requested digest and expected size."""
        reader = VerifyingReader(
            lambda start, end: objects[digest][start : end + 1],
            digest=digest,
            size=expected_size,
        )
        readers[digest] = reader
        return reader

    storage.get_prefix.side_effect = prefix
    storage.stat.side_effect = lambda digest: len(objects[digest])
    storage.open_reader.side_effect = open_reader
    storage.is_transient.return_value = False
    return readers


async def _get(app, task_id=_TASK_ID):
    """Make an ASGI request without starting the app lifespan or a listener."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        return await client.get(f"/tasks/{task_id}/archive")


async def test_layered_task_archive_preserves_binary_content_and_modes(archives):
    """The route sends a private, root-relative gzip tar of the authorized version."""
    app, session, storage = archives
    digest, objects = _layered()
    readers = _mock_objects(session, storage, digest, objects)

    response = await _get(app)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/gzip"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"] == (
        f'attachment; filename="task-{_TASK_ID}.tar.gz"'
    )
    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        assert archive.getnames() == ["assets", *_MEMBER_BYTES]
        assert archive.getmember("assets").isdir()
        for path, data in _MEMBER_BYTES.items():
            member = archive.getmember(path)
            assert member.isfile()
            assert member.uid == member.gid == 0
            assert member.uname == member.gname == ""
            assert member.mode == (0o755 if path == "run.sh" else 0o644)
            source = archive.extractfile(member)
            assert source is not None and source.read() == data
    assert set(readers) == {digest_bytes(data) for data in _MEMBER_BYTES.values()}
    assert all(reader.closed for reader in readers.values())


def _legacy_tar() -> bytes:
    """Make a root-relative gzip tar in the legacy writer's format."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("run.sh")
        info.size = len(_MEMBER_BYTES["run.sh"])
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(_MEMBER_BYTES["run.sh"]))
    return buffer.getvalue()


async def test_legacy_task_archive_passes_through_stored_bytes(archives):
    """The legacy download keeps the original archive bytes and CAS checksum."""
    app, session, storage = archives
    data = _legacy_tar()
    digest = digest_bytes(data)
    readers = _mock_objects(session, storage, digest, {digest: data})

    response = await _get(app)

    assert response.status_code == 200
    assert response.content == data
    storage.stat.assert_awaited_once_with(digest)
    storage.open_reader.assert_called_once_with(digest, expected_size=len(data))
    assert readers[digest].closed


async def test_spent_prepaid_org_cannot_pull_task_archive(archives, monkeypatch):
    """Refuse an authorized task pull before touching storage when credit is spent."""
    app, session, storage = archives
    data = _legacy_tar()
    digest = digest_bytes(data)
    _mock_objects(session, storage, digest, {digest: data})
    session.execute.return_value.one_or_none.return_value = SimpleNamespace(
        organization_id=UUID("f834127f-bfff-4def-a8ca-6da66931c3b9"),
        charges_from=datetime(2026, 1, 1, tzinfo=UTC),
        plan=BillingPlan.PREPAID,
        balance_cents=10,
    )
    monkeypatch.setattr(
        launch_gate,
        "in_flight_charges",
        AsyncMock(return_value=SimpleNamespace(total_in_flight_cents=10)),
    )
    monkeypatch.setattr(
        launch_admission,
        "require_prepaid_launch_balance",
        launch_gate.require_prepaid_launch_balance,
    )

    response = await _get(app)

    assert response.status_code == 402
    assert "add credit" in response.json()["detail"]
    storage.get_prefix.assert_not_awaited()


async def test_task_archive_meters_wire_bytes_against_the_checked_org(
    archives, monkeypatch
):
    """Count the actual gzip body using the organization returned by the gate."""
    app, session, storage = archives
    data = _legacy_tar()
    digest = digest_bytes(data)
    _mock_objects(session, storage, digest, {digest: data})
    organization_id = UUID("f834127f-bfff-4def-a8ca-6da66931c3b9")
    session.execute.return_value.one_or_none.return_value = SimpleNamespace(
        organization_id=organization_id,
        charges_from=None,
        plan=None,
        balance_cents=None,
    )
    monkeypatch.setattr(
        launch_admission,
        "require_prepaid_launch_balance",
        launch_gate.require_prepaid_launch_balance,
    )

    response = await _get(app)

    assert response.content == data
    transfer, sent, _ = transfer_metering._record_best_effort.await_args.args
    assert (transfer.organization_id, transfer.user_id) == (
        str(organization_id),
        "owner",
    )
    assert (transfer.feature, transfer.subject_id, sent) == (
        "task_pull",
        str(_TASK_ID),
        len(data),
    )
    assert session.execute.await_count == 1


async def test_task_detail_returns_null_for_the_legacy_bundle_url(
    archives, monkeypatch
):
    """An authorized detail read exposes metadata without signing a storage URL."""
    app, session, storage = archives
    session.scalar.return_value = SimpleNamespace(
        task_id=_TASK_ID,
        org="acme",
        name="demo",
        version=1,
        digest=digest_bytes(b"task"),
        archive_digest=digest_bytes(b"archive"),
        state="accepted",
        provenance="benchmark_reference",
        visibility="benchmark",
        contributor_id="owner",
        forked_from_digest=None,
        title="Demo",
        summary=None,
        domain=None,
        category=None,
        difficulty=None,
        tags=[],
        profile_version=None,
        task_format_version="1.1",
        has_structured_prompt=False,
        has_golden_trajectory=False,
        app_slugs=[],
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        superseded_by_task_id=None,
    )
    session.get.return_value = None
    storage.url_for.return_value = "https://storage.example.test/fixture"
    for related in (
        "attach_task_taxonomy",
        "attach_run_readiness",
        "attach_source_benchmark",
        "attach_fork_origin",
        "authored_task_run_status",
        "read_task_validity_gate",
    ):
        monkeypatch.setattr(tasks, related, AsyncMock(return_value=None))
    monkeypatch.setattr(
        tasks,
        "read_task_capabilities",
        AsyncMock(
            return_value=SimpleNamespace(
                can_run=True, can_run_gate=True, can_save_private=True
            )
        ),
    )
    monkeypatch.setattr(
        tasks,
        "read_credential_provenance",
        AsyncMock(return_value=CredentialProvenanceRead()),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        response = await client.get(f"/tasks/{_TASK_ID}")

    assert response.status_code == 200
    assert response.json()["bundle_url"] is None
    storage.url_for.assert_not_awaited()


async def test_absent_and_invisible_tasks_have_the_same_404_without_storage(archives):
    """The lookup uses the caller's visibility and exposes neither missing case."""
    app, session, storage = archives
    private_task = SimpleNamespace(
        archive_digest=digest_bytes(b"private"), contributor_id="another-owner"
    )

    def visible_scalar(statement):
        """Model a private row returned only if its caller filter is missing."""
        compiled = statement.compile()
        assert _TASK_ID in compiled.params.values()
        if "owner" in compiled.params.values() and "tasks.contributor_id =" in str(
            compiled
        ):
            return None
        return private_task

    session.scalar.side_effect = visible_scalar
    invisible = await _get(app)
    session.scalar.side_effect = None
    session.scalar.return_value = None
    absent = await _get(app)

    assert absent.status_code == invisible.status_code == 404
    assert absent.json() == invisible.json() == {"detail": f"no task {_TASK_ID}"}
    assert storage.mock_calls == []


async def test_anonymous_download_is_unauthorized(archives):
    """The download requires an authenticated principal before accessing CAS."""
    app, session, storage = archives

    def anonymous():
        """Refuse a request with no principal at the authentication boundary."""
        raise HTTPException(status_code=401, detail="not signed in")

    app.dependency_overrides[get_current_user] = anonymous

    response = await _get(app)

    assert response.status_code == 401
    session.scalar.assert_not_awaited()
    assert storage.mock_calls == []


@pytest.mark.parametrize("has_digest", [False, True])
async def test_indexed_task_with_missing_archive_is_a_conflict(archives, has_digest):
    """A row without an archive and an absent CAS object both return 409."""
    app, session, storage = archives
    digest = digest_bytes(b"absent archive")
    _mock_objects(session, storage, digest, {})
    if not has_digest:
        session.scalar.return_value.archive_digest = None

    response = await _get(app)

    assert response.status_code == 409
    assert (
        "archive" in response.json()["detail"] or "bundle" in response.json()["detail"]
    )
    storage.open_reader.assert_not_called()
    if not has_digest:
        assert storage.mock_calls == []


async def test_storage_outage_before_streaming_uses_retry_response(archives):
    """A provider-classified failure returns the existing 503 response."""
    app, session, storage = archives
    digest = digest_bytes(b"unreachable archive")
    _mock_objects(session, storage, digest, {})
    outage = TimeoutError("timed out")
    storage.get_prefix.side_effect = outage
    storage.is_transient.side_effect = lambda exc: exc is outage

    response = await _get(app)

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Can't reach task storage right now; retry in a moment."
    }
    storage.open_reader.assert_not_called()


@pytest.mark.parametrize("defect", ["digest", "canonical"])
async def test_bad_layered_manifests_are_refused_before_streaming(archives, defect):
    """The top-level object must match both its digest and canonical encoding."""
    app, session, storage = archives
    digest, objects = _layered()
    raw = b" " + objects[digest]
    if defect == "canonical":
        digest = digest_bytes(raw)
    _mock_objects(session, storage, digest, {digest: raw})

    response = await _get(app)

    assert response.status_code == 409
    storage.open_reader.assert_not_called()


@pytest.mark.parametrize("member_bytes", [b"", b"\x00\xfe\x80\x01"])
async def test_broken_member_aborts_body_and_closes_reader(archives, member_bytes):
    """Short and digest-mismatched objects stop the response on the first member."""
    app, session, storage = archives
    digest, objects = _layered()
    first = digest_bytes(_MEMBER_BYTES["assets/binary.dat"])
    objects[first] = member_bytes
    readers = _mock_objects(session, storage, digest, objects)

    with pytest.raises(CorruptObject):
        await _get(app)

    assert list(readers) == [first]
    assert readers[first].closed


async def test_corrupt_legacy_archive_withholds_its_last_chunk(archives):
    """A mismatched legacy object cannot send a complete unverified gzip."""
    _, session, storage = archives
    data = _legacy_tar()
    digest = digest_bytes(data)
    readers = _mock_objects(session, storage, digest, {digest: data[:-1] + b"\x01"})
    principal = Principal(user_id="owner", role=Role.CONTRIBUTOR)

    response = await download_task_archive(principal, session, storage, _TASK_ID)

    with pytest.raises(CorruptObject):
        await anext(aiter(response.body_iterator))

    assert readers[digest].closed


async def test_download_disconnect_closes_suspended_reader(archives):
    """A lost send closes the tar writer and its open CAS reader."""
    _, session, storage = archives
    data = random.Random(42).randbytes(64 * 1024)
    digest = digest_bytes(data)
    manifest = encode_layer_manifest(
        [LayerEntry("binary.dat", digest=digest, size=len(data), mode=0o644)]
    )
    archive_digest = digest_bytes(manifest)
    readers = _mock_objects(
        session, storage, archive_digest, {archive_digest: manifest, digest: data}
    )
    principal = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    response = await download_task_archive(principal, session, storage, _TASK_ID)

    async def receive() -> Message:
        """ASGI 2.4 detects the disconnect on send."""
        raise AssertionError("unexpected request body read")

    async def send(message: Message) -> None:
        """Simulate a failed socket send with a blob reader suspended."""
        if message["type"] == "http.response.body" and readers:
            assert not readers[digest].closed
            raise OSError("socket disconnected")

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    assert readers[digest].closed


def test_blob_stream_rejects_chunks_larger_than_recorded_size():
    """Reject excess bytes before yielding them, even if a reader returns them."""
    data = b"longer"
    digest = digest_bytes(data)
    storage = MagicMock(spec=ObjectStorage)
    reader = io.BytesIO(data)
    storage.open_reader.return_value = reader
    with pytest.raises(CorruptObject, match="larger than recorded"):
        next(_blob_chunks(storage, digest, size=len(data) - 1))

    assert reader.closed


def test_openapi_describes_archive_errors_at_each_stage():
    """The generated schema tells download clients how to detect an incomplete body."""
    openapi = Path(__file__).resolve().parents[1] / "openapi.json"
    responses = json.loads(openapi.read_text())["paths"]["/tasks/{task_id}/archive"][
        "get"
    ]["responses"]
    assert "gzip trailer" in responses["200"]["description"]
    for status_code in ("409", "503"):
        assert "before streaming" in responses[status_code]["description"]
