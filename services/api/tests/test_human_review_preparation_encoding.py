"""Canonical preparation encoding preserves worker, transaction and cohort ownership."""

import asyncio
import hashlib
import io
import json
import threading
from uuid import UUID

import pytest
import sqlalchemy as sa
from human_review_artifact_fixtures import use_review_request_sessions
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_human_review_credential_security import (
    _native_cohort,
)
from test_human_review_credential_security import (
    session as credential_session,
)
from test_human_reviews import OWNER, _open

from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.services import human_review_admission as admission
from ge_api.services import human_review_artifacts as artifacts
from ge_api.services import human_review_delivery as delivery
from ge_api.services import human_review_preparation as preparation
from ge_api.services import human_review_reads as reads
from ge_api.services.human_review_access import _json as canonical_json
from ge_api.services.human_review_access import renderer_policy_version
from ge_api.testing import as_user

session = credential_session


@pytest.mark.parametrize(
    "value",
    [
        {"z": [], "a": {}},
        {
            "z": [{"β": -0.0, "a": [None, True, False, 0, -2, 1.5, 1e-10]}],
            "a": 'é🌊\x00\n\t\r"\\',
        },
        *(
            {"z": "é" * size + '🌊\x00\n"\\', "a": "last"}
            for size in (16383, 16384, 16385, 32769)
        ),
    ],
    ids=("empty", "nested", "before", "boundary", "after", "multiple"),
)
def test_preparation_codec_preserves_canonical_and_default_wire_bytes(value):
    """Sorted preparation and default delivery retain their exact prior JSON bytes."""
    expected = canonical_json(value)
    assert preparation._json(value) == expected
    for sort_keys in (False, True):
        wire = json.dumps(
            value, sort_keys=sort_keys, ensure_ascii=False, separators=(",", ":")
        ).encode()
        with io.BytesIO() as handle:
            if sort_keys:
                size = delivery.encode_json(value, handle, len(wire), sort_keys=True)
            else:
                size = delivery.encode_json(value, handle, len(wire))
            assert size == len(wire)
            assert handle.read() == wire


async def _snapshots(session):
    """Read complete frozen rows independently of the request's ORM identity map."""
    snapshots = {}
    for model in (
        HumanReviewCollection,
        HumanReviewSample,
        HumanReviewPresentation,
        HumanReviewCandidate,
        HumanReviewDecision,
    ):
        table = model.__table__
        rows = await session.execute(sa.select(table).order_by(*table.primary_key))
        snapshots[table.name] = [dict(row) for row in rows.mappings()]
    return snapshots


async def _cohort_for_flow(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, flow
):
    """Keep native preparation and optionally a prior saved display for rebuilding."""
    api_app.state.review_request_sessions = use_review_request_sessions(
        api_app, session
    )
    group_id, task_id, _ = await _native_cohort(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path
    )
    path = f"/run-groups/{group_id}/human-review/{task_id}"
    if flow == "rebuild":
        _, opened = await _open(client, group_id, task_id)
        saved = await client.put(
            path + "/decision",
            headers=as_user(OWNER),
            json={
                "presentation_id": opened["presentation_id"],
                "expected_revision": 0,
                "idempotency_key": "before-encoding-rebuild",
                "outcome": "skip",
                "selected_candidate_ids": [],
            },
        )
        assert saved.status_code == 200, saved.text
        monkeypatch.setattr(artifacts, "POLICY_VERSION", "encoding-test-rebuild")
    before = await _snapshots(session)
    await session.close()
    return group_id, task_id, path, before


async def _assert_idle_preparation_backend(factory):
    """Check the retained preparation owner has no transaction or granted locks."""
    async with factory() as observer:
        rows = list(
            await observer.execute(
                sa.text(
                    "SELECT a.state, a.xact_start, EXISTS ("
                    "SELECT 1 FROM pg_locks l WHERE l.pid=a.pid AND l.granted"
                    ") AS locked FROM pg_stat_activity a "
                    "JOIN human_review_preparations r ON r.backend_pid=a.pid "
                    "AND r.backend_started_at=a.backend_start"
                )
            )
        )
    assert len(rows) == 1
    assert rows[0].state == "idle" and rows[0].xact_start is None
    assert not rows[0].locked


@pytest.mark.parametrize("flow", ["initial", "rebuild"])
async def test_full_preparation_encoding_uses_owned_worker(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, flow
):
    """Both full conversions and encodings run outside the loop and transactions."""
    _, _, path, before = await _cohort_for_flow(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, flow
    )
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered, release = asyncio.Event(), threading.Event()
    observed, encoded, writes = [], [], []
    dump = artifacts.PreparedReviewArtifacts.model_dump
    encode = preparation._json
    put = bundle_storage.put_bytes
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)

    def conversion(self, *args, **kwargs):
        """Observe the complete native model conversion without replacing its values."""
        observed.append(("conversion", threading.get_ident()))
        assert threading.get_ident() != loop_thread
        return dump(self, *args, **kwargs)

    def encoding(value):
        """Hold the first real worker encoding while its request transaction is read."""
        observed.append(("encoding", threading.get_ident()))
        assert threading.get_ident() != loop_thread
        if not encoded:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)
        result = encode(value)
        assert result == canonical_json(value)
        encoded.append(result)
        return result

    async def storage(data, **options):
        """Preserve the CAS write and observe its request transaction boundary."""
        assert not any(
            request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        writes.append(data)
        return await put(data, **options)

    monkeypatch.setattr(artifacts.PreparedReviewArtifacts, "model_dump", conversion)
    monkeypatch.setattr(preparation, "_json", encoding)
    monkeypatch.setattr(bundle_storage, "put_bytes", storage)
    pending = asyncio.create_task(
        client.post(path + "/prepare", headers=as_user(OWNER))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert api_app.state.review_request_sessions
        assert not any(
            request.in_transaction()
            for request in api_app.state.review_request_sessions
        )
        await _assert_idle_preparation_backend(factory)
    finally:
        release.set()
        completed = await asyncio.gather(pending, return_exceptions=True)
    response = completed[0]
    assert not isinstance(response, BaseException), response
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "ready"
    assert [phase for phase, _ in observed] == ["conversion", "encoding"] * 2
    assert all(thread != loop_thread for _, thread in observed)
    assert writes == encoded and len(writes) == 2
    samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).where(
                HumanReviewSample.collection_id
                == UUID(response.json()["collection_id"])
            )
        )
    )
    assert sorted(sample.prepared_digest for sample in samples) == sorted(
        "sha256:" + hashlib.sha256(value).hexdigest() for value in writes
    )
    after = await _snapshots(session)
    assert all(row in after[name] for name, rows in before.items() for row in rows)
    await session.close()
    payloads = [
        await reads._prepared_payload(bundle_storage, sample) for sample in samples
    ]
    assert sorted(canonical_json(value) for value in payloads) == sorted(writes)


@pytest.mark.parametrize("flow", ["initial", "rebuild"])
async def test_cancelled_preparation_encoding_drains_before_release(
    client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, flow
):
    """Cancellation retains admission through encoding and cannot mutate frozen rows."""
    group_id, task_id, path, before = await _cohort_for_flow(
        client, session, users, monkeypatch, bundle_storage, api_app, tmp_path, flow
    )
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered, exited, release = asyncio.Event(), asyncio.Event(), threading.Event()
    encode = preparation._json
    writes, encoded = [], []
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)

    def encoding(value):
        """Retain the real worker until repeated cancellation has reached its owner."""
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(timeout=5)
            result = encode(value)
            assert result == canonical_json(value)
            encoded.append(result)
            return result
        finally:
            loop.call_soon_threadsafe(exited.set)

    async def storage(data, **options):
        """Record any forbidden CAS publication after the request was cancelled."""
        writes.append(data)
        raise AssertionError("cancelled encoding reached storage")

    monkeypatch.setattr(preparation, "_json", encoding)
    monkeypatch.setattr(bundle_storage, "put_bytes", storage)
    pending = asyncio.create_task(
        client.post(path + "/prepare", headers=as_user(OWNER))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await _assert_idle_preparation_backend(factory)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done() and not exited.is_set()
        assert any(key[:2] == (group_id, task_id) for key in preparation._IN_FLIGHT)
        async with (
            factory() as observer,
            admission.preparation_reservation(
                observer, OWNER, group_id, task_id, renderer_policy_version()
            ) as admitted,
        ):
            assert not admitted
    finally:
        release.set()
        completed = await asyncio.gather(pending, return_exceptions=True)
    assert isinstance(completed[0], asyncio.CancelledError)
    assert exited.is_set()
    assert len(encoded) == 1
    assert not writes
    assert not any(key[:2] == (group_id, task_id) for key in preparation._IN_FLIGHT)
    assert await _snapshots(session) == before
    await session.close()
    async with (
        factory() as observer,
        admission.preparation_reservation(
            observer, OWNER, group_id, task_id, renderer_policy_version()
        ) as admitted,
    ):
        assert admitted
