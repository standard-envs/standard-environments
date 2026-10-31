"""Document admission releases request transactions and rechecks frozen handles."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_human_reviews import EDITOR, OWNER, VIEWER, _cohort, _open

from ge_api.db.tables import RunGroup, Trial, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewPresentation,
    HumanReviewReadReservation,
    HumanReviewSample,
)
from ge_api.deps import get_session
from ge_api.services import human_review_delivery as delivery
from ge_api.services import human_review_read_admission as admission
from ge_api.services import human_review_reads as reads
from ge_api.testing import as_user
from ge_core.ports.identity import Role


async def _assert_idle_read_backend(factory):
    """Inspect the admitted backend without leaving an observer transaction open."""
    async with factory() as observer:
        state = (
            await observer.execute(
                sa.text(
                    "SELECT a.state, a.xact_start, EXISTS ("
                    "SELECT 1 FROM pg_locks l WHERE l.pid = a.pid AND l.granted"
                    ") AS locked FROM pg_stat_activity a "
                    "JOIN human_review_read_reservations r ON r.backend_pid = a.pid "
                    "AND r.backend_started_at = a.backend_start"
                )
            )
        ).one()
        assert state.state == "idle"
        assert state.xact_start is None
        assert not state.locked


@pytest.fixture
async def read_cohort(client, isolated_engine, monkeypatch, bundle_storage, api_app):
    """Use real request sessions so a held transaction cannot hide behind savepoints."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    requests = []

    async def session_override():
        """Retain request session handles only for transaction-lifetime assertions."""
        async with factory() as request:
            requests.append(request)
            yield request
            await request.commit()

    api_app.dependency_overrides[get_session] = session_override
    async with factory() as seed:
        seed.add_all(
            User(user_id=name, role=role)
            for name, role in (
                (OWNER, Role.CONTRIBUTOR),
                (EDITOR, Role.CONTRIBUTOR),
                (VIEWER, Role.LAB),
                ("dev-admin", Role.ADMIN),
            )
        )
        await seed.commit()
        benchmark_id, group_id, task_id, _ = await _cohort(
            client, seed, None, monkeypatch, bundle_storage, api_app
        )
        await seed.commit()
    path, opened = await _open(client, group_id, task_id, user=EDITOR)
    saved = await client.put(
        path + "/decision",
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "read-evidence",
            "outcome": "skip",
        },
        headers=as_user(EDITOR),
    )
    assert saved.status_code == 200, saved.text
    return factory, requests, benchmark_id, path, opened


@pytest.mark.parametrize("document", ["original", "revised", "redline", "evidence"])
async def test_document_reads_release_request_transaction_during_cas(
    client, read_cohort, monkeypatch, document
):
    """Every CAS-backed route closes its request transaction before bulk reads."""
    factory, requests, _, path, opened = read_cohort
    original = reads._prepared_payload
    calls = 0

    async def payload(storage, sample, **options):
        """Assert transaction release at the exact shared CAS entrypoint."""
        nonlocal calls
        calls += 1
        assert not requests[-1].in_transaction()
        await _assert_idle_read_backend(factory)
        return await original(storage, sample, **options)

    monkeypatch.setattr(reads, "_prepared_payload", payload)
    candidate = opened["candidates"][0]["candidate_id"]
    suffix = "evidence" if document == "evidence" else f"documents/{document}"
    response = await client.get(
        f"{path}/candidates/{candidate}/{suffix}", headers=as_user(EDITOR)
    )
    assert response.status_code == 200, response.text
    assert calls == 1
    if document == "evidence":
        assert response.json()["changes"] == {"explanation": "private explanation"}
    else:
        assert response.json()["srcdoc"] == f"<p>Synthetic {document}</p>"
    assert response.headers["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("document", ["revised", "evidence"])
@pytest.mark.parametrize(
    "change", ["grant", "other_sample", "presentation", "group", "policy"]
)
async def test_document_reads_reauthorize_after_cas(
    client, read_cohort, monkeypatch, document, change
):
    """Revocation or a deleted personal handle prevents bytes read under old grants."""
    factory, _, benchmark_id, path, opened = read_cohort
    entered, release = asyncio.Event(), asyncio.Event()
    original = reads._prepared_payload
    candidate = opened["candidates"][0]["candidate_id"]
    suffix = "evidence" if document == "evidence" else f"documents/{document}"

    async def payload(storage, sample, **options):
        """Hold bulk I/O while another committed transaction changes access."""
        entered.set()
        await release.wait()
        return await original(storage, sample, **options)

    monkeypatch.setattr(reads, "_prepared_payload", payload)
    pending = asyncio.create_task(
        client.get(f"{path}/candidates/{candidate}/{suffix}", headers=as_user(EDITOR))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with factory() as changer:
            if change == "policy":

                def changed_policy():
                    """Change policy after the request captured its handle."""
                    return "changed-display-policy"

                monkeypatch.setattr(reads, "renderer_policy_version", changed_policy)
            elif change == "grant":
                await changer.execute(
                    sa.delete(CustomBenchmarkShare).where(
                        CustomBenchmarkShare.benchmark_id == benchmark_id,
                        CustomBenchmarkShare.user_id == EDITOR,
                    )
                )
            elif change == "other_sample":
                samples = list(await changer.scalars(sa.select(HumanReviewSample)))
                selected = await changer.scalar(
                    sa.select(HumanReviewSample.sample_id)
                    .join(
                        HumanReviewCandidate,
                        HumanReviewCandidate.sample_id == HumanReviewSample.sample_id,
                    )
                    .where(HumanReviewCandidate.candidate_id == UUID(candidate))
                )
                other = next(
                    sample for sample in samples if sample.sample_id != selected
                )
                await changer.execute(
                    sa.update(Trial)
                    .where(Trial.trial_id == other.trial_id)
                    .values(owner_only=True)
                )
            elif change == "group":
                await changer.execute(
                    sa.delete(RunGroup).where(
                        RunGroup.group_id == UUID(path.split("/")[2])
                    )
                )
            else:
                await changer.execute(
                    sa.delete(HumanReviewPresentation).where(
                        HumanReviewPresentation.presentation_id
                        == UUID(opened["presentation_id"])
                    )
                )
            await changer.commit()
        async with (
            factory() as check,
            admission.read_reservation(check, EDITOR) as admitted,
        ):
            assert not admitted
        release.set()
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == (409 if change == "policy" else 404), (
            response.text
        )
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("bound", ["principal", "global"])
async def test_document_read_admission_refuses_before_cas(
    client, read_cohort, monkeypatch, bound
):
    """Repeated personal handles still consume each logical read's global budget."""
    factory, _, _, path, opened = read_cohort
    monkeypatch.setattr(admission.admission, "MAX_ACTIVE_PREPARATIONS", 1)
    calls = 0

    async def payload(*_args, **_kwargs):
        """Expose an admission bypass without performing any storage work."""
        nonlocal calls
        calls += 1
        raise AssertionError("refused read reached CAS")

    monkeypatch.setattr(reads, "_prepared_payload", payload)
    holder = EDITOR if bound == "principal" else OWNER
    async with (
        factory() as session,
        admission.read_reservation(session, holder) as admitted,
    ):
        assert admitted
        response = await client.get(
            f"{path}/candidates/{opened['candidates'][0]['candidate_id']}"
            "/documents/revised",
            headers=as_user(EDITOR),
        )
        assert response.status_code == 409, response.text
        assert calls == 0
        assert response.headers["Cache-Control"] == "private, no-store"


async def test_read_reservations_use_idle_backends_and_release_all_slots(
    isolated_engine,
):
    """Read limits span sessions without a transaction or group-owned lease rows."""
    factory = async_sessionmaker(isolated_engine)
    async with factory() as first, factory() as second, factory() as observer:
        first.add(
            HumanReviewReadReservation(
                token=uuid4(),
                principal_id=EDITOR,
                backend_pid=2147483647,
                backend_started_at=datetime.now(UTC),
            )
        )
        await first.commit()
        async with admission.read_reservation(first, EDITOR) as admitted:
            assert admitted
            states = list(
                await observer.execute(
                    sa.text(
                        "SELECT DISTINCT a.state, a.xact_start FROM pg_stat_activity a "
                        "JOIN human_review_read_reservations r "
                        "ON r.backend_pid = a.pid "
                        "AND r.backend_started_at = a.backend_start"
                    ),
                )
            )
            assert states and all(row.state == "idle" for row in states)
            assert all(row.xact_start is None for row in states)
            assert (
                await observer.scalar(
                    sa.select(sa.func.count()).select_from(HumanReviewReadReservation)
                )
                == 1
            )
            async with admission.read_reservation(second, EDITOR) as duplicate:
                assert not duplicate
        async with admission.read_reservation(second, EDITOR) as reclaimed:
            assert reclaimed


async def test_cancelled_document_read_keeps_admission_until_worker_finishes(
    client, read_cohort, monkeypatch, bundle_storage
):
    """Cancellation keeps the read budget until its storage worker ends."""
    import threading

    factory, _, _, path, opened = read_cohort
    entered, closed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = bundle_storage.open_reader

    @contextmanager
    def reader(*args, **kwargs):
        """Hold the real reader through request cancellation and observe its close."""
        try:
            with original(*args, **kwargs) as handle:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(timeout=5):
                    raise AssertionError("test did not release the CAS reader")
                yield handle
        finally:
            loop.call_soon_threadsafe(closed.set)

    monkeypatch.setattr(bundle_storage, "open_reader", reader)
    pending = asyncio.create_task(
        client.get(
            f"{path}/candidates/{opened['candidates'][0]['candidate_id']}"
            "/documents/revised",
            headers=as_user(EDITOR),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await _assert_idle_read_backend(factory)
        pending.cancel()
        async with (
            factory() as session,
            admission.read_reservation(session, EDITOR) as admitted,
        ):
            assert not admitted
        assert not pending.done()
        assert not closed.is_set()
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
    finally:
        release.set()
        await asyncio.wait_for(closed.wait(), timeout=5)
        with pytest.raises(asyncio.CancelledError):
            await pending
    async with (
        factory() as session,
        admission.read_reservation(session, EDITOR) as admitted,
    ):
        assert admitted


@pytest.mark.parametrize("read_first", [False, True])
@pytest.mark.parametrize("bound", ["principal", "global"])
async def test_reads_and_preparations_share_retained_io_budget(
    isolated_engine, monkeypatch, read_first, bound
):
    """One resource kind cannot bypass a budget already held by the other kind."""
    shared = admission.admission
    if bound == "global":
        monkeypatch.setattr(shared, "MAX_ACTIVE_PREPARATIONS", 1)
    factory = async_sessionmaker(isolated_engine)
    holder = EDITOR if bound == "principal" else OWNER
    async with factory() as first, factory() as second:
        preparation = shared.preparation_reservation(
            first if not read_first else second,
            holder if not read_first else EDITOR,
            uuid4(),
            uuid4(),
            "synthetic-policy",
        )
        reading = admission.read_reservation(
            first if read_first else second,
            holder if read_first else EDITOR,
        )
        leading, following = (
            (reading, preparation) if read_first else (preparation, reading)
        )
        async with leading as admitted:
            assert admitted
            async with following as duplicate:
                assert not duplicate


async def test_read_backend_redaction_preserves_live_owner(session):
    """A hidden backend start time keeps an active read reservation live."""
    statement = sa.text(
        "SELECT "
        + str(
            admission.admission._orphaned_reservations(HumanReviewReadReservation)
        ).replace(
            "pg_stat_activity AS a",
            "(SELECT 101 AS pid, NULL::timestamptz AS backend_start) AS a",
        )
        + " AS orphaned FROM "
        "(SELECT 101 AS backend_pid, now() AS backend_started_at) "
        "AS human_review_read_reservations"
    )
    assert await session.scalar(statement) is False


async def _deliver_document(api_app, path, send):
    """Exercise the actual app stack with a controllable outer ASGI transport."""
    received = False

    async def receive():
        """Keep the HTTP connection open unless its request task is cancelled."""
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    await api_app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "server": ("testserver", 80),
            "client": ("test", 1),
            "headers": [(b"x-dev-user", EDITOR.encode())],
        },
        receive,
        send,
    )


@pytest.mark.parametrize("document", ["original", "revised", "redline", "evidence"])
async def test_document_admission_survives_full_stack_outer_send(
    client, read_cohort, api_app, document
):
    """All read kinds retain admission and close DB transactions under backpressure."""
    factory, requests, _, path, opened = read_cohort
    entered, release = asyncio.Event(), asyncio.Event()
    headers, chunks = {}, []

    async def send(message):
        """Block outside BaseHTTPMiddleware after its inner send was acknowledged."""
        if message["type"] == "http.response.start":
            headers.update(dict(message["headers"]))
            assert message["status"] == 200
        if body := message.get("body"):
            chunks.append(body)
            assert not requests[-1].in_transaction()
            entered.set()
            await release.wait()

    candidate = opened["candidates"][0]["candidate_id"]
    suffix = "evidence" if document == "evidence" else f"documents/{document}"
    pending = asyncio.create_task(
        _deliver_document(api_app, f"{path}/candidates/{candidate}/{suffix}", send)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await _assert_idle_read_backend(factory)
        async with (
            factory() as observer,
            admission.read_reservation(observer, EDITOR) as admitted,
        ):
            assert not admitted
        assert not pending.done()
        release.set()
        await asyncio.wait_for(pending, timeout=5)
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert headers[b"cache-control"] == b"private, no-store"
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert b"default-src 'none'" in headers[b"content-security-policy"]
    assert all(len(chunk) <= delivery.DELIVERY_CHUNK_BYTES for chunk in chunks)
    assert len(b"".join(chunks)) == int(headers[b"content-length"])
    async with (
        factory() as observer,
        admission.read_reservation(observer, EDITOR) as admitted,
    ):
        assert admitted


@pytest.mark.parametrize("failure", ["disconnect", "timeout", "repeated_cancel"])
async def test_document_delivery_failure_releases_admission_after_cleanup(
    client, read_cohort, api_app, monkeypatch, failure
):
    """Disconnects, deadlines and repeated cancellation cannot leak admitted reads."""
    factory, _, _, path, opened = read_cohort
    entered, release = asyncio.Event(), asyncio.Event()
    if failure == "timeout":
        monkeypatch.setattr(delivery, "DELIVERY_SECONDS", 0.05)

    async def send(message):
        """Fail or block only the actual outer body delivery."""
        if message.get("body"):
            entered.set()
            await release.wait()
            if failure == "disconnect":
                raise OSError("synthetic client disconnected")

    candidate = opened["candidates"][0]["candidate_id"]
    pending = asyncio.create_task(
        _deliver_document(
            api_app, f"{path}/candidates/{candidate}/documents/revised", send
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with (
            factory() as observer,
            admission.read_reservation(observer, EDITOR) as admitted,
        ):
            assert not admitted
        if failure == "disconnect":
            release.set()
        elif failure == "repeated_cancel":
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
        expected = (
            OSError
            if failure == "disconnect"
            else TimeoutError
            if failure == "timeout"
            else asyncio.CancelledError
        )
        with pytest.raises(expected):
            await asyncio.wait_for(pending, timeout=5)
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
    async with (
        factory() as observer,
        admission.read_reservation(observer, EDITOR) as admitted,
    ):
        assert admitted


@pytest.mark.parametrize("change", ["grant", "repeated_cancel"])
async def test_document_encoding_retains_ownership_and_rechecks_before_delivery(
    client, read_cohort, monkeypatch, change
):
    """Encoding never outlives admission or bypasses a later authorization recheck."""
    import threading

    factory, requests, benchmark_id, path, opened = read_cohort
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = reads.encode_json
    handles = []

    def encode(value, handle, max_bytes):
        """Hold the actual encoder worker while access or cancellation changes."""
        handles.append(handle)
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(timeout=5):
            raise AssertionError("test did not release JSON encoding")
        assert not handle.closed
        return original(value, handle, max_bytes)

    monkeypatch.setattr(reads, "encode_json", encode)
    candidate = opened["candidates"][0]["candidate_id"]
    pending = asyncio.create_task(
        client.get(
            f"{path}/candidates/{candidate}/documents/revised",
            headers=as_user(EDITOR),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not requests[-1].in_transaction()
        await _assert_idle_read_backend(factory)
        if change == "grant":
            async with factory() as changer:
                await changer.execute(
                    sa.delete(CustomBenchmarkShare).where(
                        CustomBenchmarkShare.benchmark_id == benchmark_id,
                        CustomBenchmarkShare.user_id == EDITOR,
                    )
                )
                await changer.commit()
        else:
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
        async with (
            factory() as observer,
            admission.read_reservation(observer, EDITOR) as admitted,
        ):
            assert not admitted
        assert handles and not handles[0].closed
        release.set()
        if change == "grant":
            response = await asyncio.wait_for(pending, timeout=5)
            assert response.status_code == 404, response.text
            assert "Synthetic revised" not in response.text
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, timeout=5)
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert all(handle.closed for handle in handles)
    async with (
        factory() as observer,
        admission.read_reservation(observer, EDITOR) as admitted,
    ):
        assert admitted
