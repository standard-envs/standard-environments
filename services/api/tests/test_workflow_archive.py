"""What a workflow's owner downloads of it, and that no part passes for the whole."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import threading
import zipfile
import zlib
from collections.abc import AsyncIterator, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from custom_benchmarks_unit_support import Result, Scalars
from fastapi import FastAPI
from selected_reads_support import selected_rows
from starlette.types import Message, Scope

from ge_api import deps
from ge_api.db.tables import (
    TraceFolder,
    TraceFolderShare,
    TraceGroup,
    TraceLane,
    TraceRun,
    TraceSession,
)
from ge_api.db.tables.traces import TraceGroupStatus, TraceSource
from ge_api.routers import workflows
from ge_api.routers.settings import zipped_run_files
from ge_api.services import workflow_archive
from ge_api.services.refinement_service import RefinementService
from ge_api.services.zip_stream import zipped
from ge_api.settings import ApiSettings
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import (
    GcsNamedObjectStore,
    LocalNamedObjectStore,
    NamedObjectMissing,
)
from ge_core.live_relay import workflow_prefix
from ge_core.ports.identity import Principal, Role
from ge_core.storage_stream import (
    SMALL_OBJECT_BYTES,
    STREAM_CHUNK_BYTES,
    CorruptObject,
)

NOW = datetime(2026, 12, 24, tzinfo=UTC)
WORKFLOW = UUID(int=1)
READY, CONVERTING, LANE = UUID(int=2), UUID(int=3), UUID(int=4)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
ROOT = f"workflow-{WORKFLOW}"
PREFIX = workflow_prefix(OWNER.user_id, WORKFLOW)
RUN = "review/2026-12-24-nightly"
TRACES = {
    f"{RUN}/run.json": b'{"run": "nightly"}',
    f"{RUN}/atif/codex/one.json": b'{"steps": []}',
    f"{RUN}/live/{UUID(int=9)}/batches/00000001.jsonl": b'{"step_id": 1}\n',
}
KEPT = {"records.json": b'{"rounds": []}', "plans/shop-1/1.md": b"# Plan\n" * 90_000}
SERVICE = "https://refinement.example.com"
HELD = {"workflows": [{"id": str(WORKFLOW)}]}


def _pem() -> str:
    """A private key for the claim."""
    text = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return text.decode()


def _tar(files: dict[str, bytes], *, ended: bool = True) -> bytes:
    """A tar as the service sends it, or one that stops after a file."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        stops = tar.offset
    return out.getvalue() if ended else out.getvalue()[:stops]


class Body(httpx.AsyncByteStream):
    """An answer's body that can break off or never go on, and knows it was closed."""

    def __init__(self, data: bytes, then: Callable[[], Any] | None = None) -> None:
        """Send *data* in pieces, then do *then*."""
        self.data, self.then, self.closed = data, then, False
        self.waiting = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """Pieces that end anywhere, as a network's do."""
        for at in range(0, len(self.data), 70_001):
            yield self.data[at : at + 70_001]
        if self.then:
            self.waiting.set()
            await self.then()

    async def aclose(self) -> None:
        """The app hung up."""
        self.closed = True


async def _broken() -> None:
    """What httpx raises when the other side goes away."""
    raise httpx.RemoteProtocolError("peer closed connection")


class Session:
    """Stored rows that the route's own statements are run over."""

    def __init__(self, rows: Iterable[Any]) -> None:
        """Hold *rows*."""
        self.rows = list(rows)

    async def execute(self, statement: Any) -> Result:
        """Every row matching *statement*."""
        return Result(selected_rows(statement, self.rows, now=NOW))

    async def scalar(self, statement: Any) -> Any:
        """The first row's first column."""
        return next(iter(await self.scalars(statement)), None)

    async def scalars(self, statement: Any) -> Scalars:
        """The first column of each row."""
        found = selected_rows(statement, self.rows, now=NOW)
        return Scalars(row[0] for row in found)

    async def commit(self) -> None:
        """Nothing is written."""

    async def close(self) -> None:
        """From here on the stored rows can't be read."""
        self.rows = []


class World:
    """One workflow with a saved run, two uploads and a refinement service."""

    def __init__(self, folder: Path) -> None:
        """Keep the files where the app reads them."""
        self.traces: LocalNamedObjectStore | GcsNamedObjectStore = (
            LocalNamedObjectStore(folder / "traces")
        )
        self.storage = LocalFileStorage(folder / "cas")
        self.answers: dict[str, Callable[[], httpx.Response]] = {
            "/archive": lambda: httpx.Response(200, stream=Body(_tar(KEPT)))
        }
        self.asked: list[str] = []
        self.url = SERVICE
        self.rows: list[Any] = []

    async def fill(self) -> None:
        """Store the runs' files and the uploads."""
        for name, data in TRACES.items():
            await self.traces.write(PREFIX + name, data)
        await self.traces.write(
            f"{workflow_prefix(OWNER.user_id, UUID(int=8))}x/run.json", b"another's"
        )
        self.rows = [
            TraceFolder(
                folder_id=WORKFLOW,
                owner_id=OWNER.user_id,
                name="Night shift",
                created_at=NOW,
            ),
            TraceFolderShare(folder_id=WORKFLOW, user_id=SHAREE.user_id),
            *(
                TraceGroup(
                    group_id=group_id,
                    folder_id=WORKFLOW,
                    label=label,
                    source=TraceSource.CODEX,
                    status=state,
                    failure=None,
                    uploaded_at=NOW,
                )
                for group_id, label, state in (
                    (READY, "Tuesday", TraceGroupStatus.READY),
                    (CONVERTING, "Wednesday", TraceGroupStatus.CONVERTING),
                )
            ),
            TraceLane(
                lane_id=LANE,
                group_id=READY,
                parent_lane_id=None,
                agent_id="lead",
                harness="codex",
                native_digest=(await self.storage.put_bytes(b"masked log")).digest,
                atif_digest=None,
                event_count=3,
                started_at=NOW,
                ended_at=None,
                depth=0,
            ),
        ]

    def _service(self, request: httpx.Request) -> httpx.Response:
        """The service's answer to one address."""
        path = request.url.path.removeprefix(f"/v1/workflows/{WORKFLOW}")
        self.asked.append(path)
        return self.answers[path]()

    def app(self, who: Principal) -> FastAPI:
        """The app as *who* reaches it."""
        settings = ApiSettings(
            _env_file=None,
            refinement_service_url=self.url,
            refinement_claim_private_key=_pem(),
        )
        app = FastAPI()
        app.include_router(workflows.router)
        app.state.api_settings = settings
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        session = Session(self.rows)
        app.dependency_overrides |= {
            deps.get_current_user: lambda: who,
            deps.get_session: lambda: session,
            deps.get_workflow_trace_store: lambda: self.traces,
            deps.get_object_storage: lambda: self.storage,
        }
        return app

    async def get(self, who: Principal = OWNER) -> httpx.Response:
        """The download, whole; what breaks it off is raised."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app(who)), base_url="http://test"
        ) as client:
            return await client.get(f"/workflows/{WORKFLOW}/archive")

    async def get_run(self, run_id: UUID, who: Principal = OWNER) -> httpx.Response:
        """One run's download, whole; what breaks it off is raised."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app(who)), base_url="http://test"
        ) as client:
            return await client.get(f"/workflows/{WORKFLOW}/runs/{run_id}/archive")


@pytest.fixture
async def world(tmp_path: Path) -> World:
    """A filled workflow."""
    made = World(tmp_path)
    await made.fill()
    return made


def _unzipped(answer: httpx.Response) -> dict[str, bytes]:
    """Every file of the zip, each checked against its own checksum."""
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        return {
            info.filename.removeprefix(f"{ROOT}/"): archive.read(info)
            for info in archive.infolist()
        }


class _Bucket:
    """An in-memory bucket where an object can change after it is listed."""

    def __init__(self, files: dict[str, bytes]) -> None:
        """Start each object at generation seven."""
        self.files = {PREFIX + name: data for name, data in files.items()}
        self.generations = dict.fromkeys(self.files, 7)
        self.reads: dict[str, list[tuple[int | None, int | None, int | None]]] = {}
        self.reads_lock = threading.Lock()
        self.lookups: list[str] = []
        self.before_read: Callable[[str], None] | None = None

    def bucket(self, name: str) -> _Bucket:
        """Expose this bucket to the store."""
        return self

    def blob(self, name: str) -> _Blob:
        """Address the live object by name."""
        return _Blob(self, name)

    def list_blobs(
        self, bucket: _Bucket, *, prefix: str, **options: Any
    ) -> list[_Blob]:
        """Return listing metadata in reverse order to exercise ZIP order."""
        return [
            self.blob(name)
            for name in reversed(sorted(self.files))
            if name.startswith(prefix)
        ]


class _Blob:
    """The portion of the GCS blob API used to list and download traces."""

    def __init__(self, bucket: _Bucket, name: str) -> None:
        """Capture listing metadata while leaving downloads addressed by name."""
        self.bucket, self.name = bucket, name
        self.generation = bucket.generations.get(name)
        self.size = len(bucket.files.get(name, b""))

    def exists(self) -> bool:
        """Check the live name as the prior ZIP reader did."""
        self.bucket.lookups.append(self.name)
        return self.name in self.bucket.files

    def open(self, mode: str) -> io.BytesIO:
        """Read the live name as the prior ZIP reader did."""
        return io.BytesIO(self.bucket.files[self.name])

    def download_as_bytes(
        self,
        *,
        start: int | None = None,
        end: int | None = None,
        if_generation_match: int | None = None,
        **options: Any,
    ) -> bytes:
        """Apply the GCS generation precondition and inclusive byte range."""
        from google.api_core.exceptions import NotFound, PreconditionFailed

        with self.bucket.reads_lock:
            self.bucket.reads.setdefault(self.name, []).append(
                (start, end, if_generation_match)
            )
        if self.bucket.before_read:
            self.bucket.before_read(self.name)
        if self.name not in self.bucket.files:
            raise NotFound(self.name)
        if if_generation_match not in (None, self.bucket.generations[self.name]):
            raise PreconditionFailed(self.name)
        data = self.bucket.files[self.name]
        return data[start : None if end is None else end + 1]


async def test_workflow_zip_reads_the_listed_gcs_generation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The GCS body matches the legacy ZIP and fetches only the listed bytes."""
    readme = workflow_archive.WorkflowArchive.readme
    monkeypatch.setattr(
        workflow_archive.WorkflowArchive, "readme", lambda self, now: readme(self, NOW)
    )
    traces = TRACES | {
        f"{RUN}/atif/codex/empty.json": b"",
        f"{RUN}/atif/codex/large.json": b"x" * (SMALL_OBJECT_BYTES + 13),
    }
    for name in traces.keys() - TRACES.keys():
        await world.traces.write(PREFIX + name, traces[name])
    legacy = await world.get()
    bucket = _Bucket(traces)
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    cloud = await world.get()

    assert cloud.content == legacy.content
    assert bucket.lookups == []
    expected: dict[str, list[tuple[int | None, int | None, int | None]]] = {
        PREFIX + name: (
            [(None, None, 7)]
            if len(data) <= SMALL_OBJECT_BYTES
            else [
                (0, STREAM_CHUNK_BYTES - 1, 7),
                (STREAM_CHUNK_BYTES, SMALL_OBJECT_BYTES - 1, 7),
                (SMALL_OBJECT_BYTES, len(data) - 1, 7),
            ]
        )
        for name, data in traces.items()
    }
    actual = {
        name: sorted(calls, key=lambda call: -1 if call[0] is None else call[0])
        for name, calls in bucket.reads.items()
    }
    assert actual == expected


@pytest.mark.parametrize("single_run", [False, True], ids=["workflow", "run"])
async def test_archive_prefetch_window_and_fast_deflate(
    monkeypatch: pytest.MonkeyPatch, single_run: bool
) -> None:
    """Fetch 16 chunks ahead while writing pinned members in order at level 1."""
    traces = {
        f"{RUN}/atif/codex/{index:02}.json": f'{{"index": {index}}}'.encode()
        for index in range(20)
    }
    bucket = _Bucket(traces)
    store = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    prefix = f"{PREFIX}{RUN}/" if single_run else PREFIX
    listed = {
        entry.name.removeprefix(prefix): entry
        for entry in await store.list_objects(prefix)
    }
    archive: workflow_archive.RunArchive | workflow_archive.WorkflowArchive
    if single_run:
        archive = workflow_archive.RunArchive(
            UUID(int=10),
            WORKFLOW,
            "Night shift",
            "review",
            "2026-12-24-nightly",
            "Nightly",
            prefix,
            list(listed),
            listed,
        )
        body = archive.chunks(store)
    else:
        archive = workflow_archive.WorkflowArchive(
            WORKFLOW,
            "Night shift",
            prefix,
            list(listed),
            workflow_archive.Uploads(),
            False,
            None,
            listed,
        )
        body = archive.chunks(store, Mock())

    root = archive.root
    member_prefix = "" if single_run else "traces/"
    members = {
        f"{root}/{member_prefix}{(PREFIX + name).removeprefix(prefix)}": data
        for name, data in traces.items()
    }

    read_ahead = {PREFIX + name for name in list(traces)[1:17]}
    overlapping = threading.Barrier(17, timeout=0.5)

    def hold_prefetched_read(name: str) -> None:
        """Hold all 16 lookahead reads while the writer sends the first chunk."""
        if name in read_ahead:
            overlapping.wait()

    bucket.before_read = hold_prefetched_read
    first_member = next(iter(members)).encode()
    with ThreadPoolExecutor(max_workers=20) as pool:
        monkeypatch.setattr(workflow_archive, "blocking_pool", lambda: pool)
        with (
            patch.object(pool, "submit", wraps=pool.submit) as submitted,
            patch.object(zipfile, "ZipFile", wraps=zipfile.ZipFile) as writer,
            closing(body),
        ):
            parts = []
            for part in body:
                parts.append(part)
                if first_member in part:
                    break
            assert submitted.call_count == 17  # One current chunk and 16 ahead.
            overlapping.wait()
            parts.extend(body)

    assert writer.call_args.kwargs.get("compresslevel") == 1
    assert bucket.reads == {PREFIX + name: [(None, None, 7)] for name in traces}
    with zipfile.ZipFile(io.BytesIO(b"".join(parts))) as zip_archive:
        assert zip_archive.namelist() == [f"{root}/README.md", *members]
        assert {name: zip_archive.read(name) for name in members} == members


@pytest.mark.parametrize("level", [None, 1], ids=["default", "fast"])
def test_zipped_compression_round_trip(level: int | None) -> None:
    """Preserve default compression and pass an explicit level to the ZIP writer."""
    payload = b"saved trace\n" * 1024
    members = [("trace.txt", lambda: io.BytesIO(payload))]
    with patch.object(zipfile, "ZipFile", wraps=zipfile.ZipFile) as writer:
        body = (
            zipped(members, "r")
            if level is None
            else zipped(members, "r", compresslevel=level)
        )
        made = b"".join(body)
    assert writer.call_args.kwargs.get("compresslevel") == level
    expected_level = zlib.Z_DEFAULT_COMPRESSION if level is None else level
    compressed = zlib.compress(payload, expected_level, wbits=-zlib.MAX_WBITS)
    with zipfile.ZipFile(io.BytesIO(made)) as archive:
        info = archive.getinfo("r/trace.txt")
        assert info.compress_type == zipfile.ZIP_DEFLATED
        assert info.compress_size == len(compressed)
        assert archive.read(info) == payload


@pytest.mark.parametrize("changed", ["missing", "replaced", "short"])
async def test_listed_gcs_trace_failure_breaks_the_zip(
    world: World, changed: str
) -> None:
    """A ZIP cannot finish successfully if a listed trace can't be read exactly."""
    name = f"{RUN}/atif/codex/one.json"
    full = PREFIX + name
    bucket = _Bucket({name: b"x" * (SMALL_OBJECT_BYTES + 13)})
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)

    async def after_listing() -> None:
        """Change the only trace before the ZIP begins reading it."""
        if changed == "missing":
            del bucket.files[full]
        elif changed == "replaced":
            bucket.generations[full] += 1
        else:
            bucket.files[full] = bucket.files[full][:-1]

    sent = Body(_tar(KEPT), after_listing)
    world.answers["/archive"] = lambda: httpx.Response(200, stream=sent)
    error = NamedObjectMissing if changed == "missing" else CorruptObject
    with pytest.raises(error, match=name):
        await world.get()
    assert sent.closed


async def test_gcs_zip_checks_owner_and_never_reads_an_unsafe_path(
    world: World,
) -> None:
    """Read-ahead is subject to the same owner and path checks as the ZIP."""
    bucket = _Bucket({"../escape.json": b"bad path"})
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    assert (await world.get(SHAREE)).status_code == 404
    with pytest.raises(workflow_archive.Incomplete, match="outside its folder"):
        await world.get()
    assert bucket.reads == {}
    assert bucket.lookups == []


async def test_concurrent_gcs_exports_have_independent_ordered_reads(
    world: World,
) -> None:
    """Two response writers can read the same prefix without sharing their cursors."""
    bucket = _Bucket(TRACES)
    both_reading = threading.Barrier(2, timeout=0.5)
    first_name = PREFIX + min(TRACES)

    def await_other_export(name: str) -> None:
        """Require both requests for their first member to overlap."""
        if name == first_name:
            both_reading.wait()

    bucket.before_read = await_other_export
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    async with asyncio.timeout(1):
        first, second = await asyncio.gather(world.get(), world.get())
    expected = {f"traces/{name}": data for name, data in sorted(TRACES.items())}
    for response in (first, second):
        actual = {
            name: data
            for name, data in _unzipped(response).items()
            if name.startswith("traces/")
        }
        assert list(actual.items()) == list(expected.items())


@pytest.mark.parametrize("cancel_request", [False, True], ids=["disconnect", "cancel"])
async def test_cancelled_gcs_zip_finishes_outstanding_reads(
    world: World, monkeypatch: pytest.MonkeyPatch, cancel_request: bool
) -> None:
    """A reader going away closes the writer and drains the prefetched requests."""
    loop = asyncio.get_running_loop()
    later_read = asyncio.Event()
    first_sent = asyncio.Event()
    joining = asyncio.Event()
    allow_disconnect = asyncio.Event()
    release = threading.Event()
    first = f"{RUN}/atif/codex/aa.json"
    bucket = _Bucket(
        {first: b"first"}
        | {f"{RUN}/atif/codex/zz-{index}.json": b"later" for index in range(20)}
    )
    joined = threading.Event()
    original_wait = workflow_archive.wait

    def observe_join(futures: Any) -> Any:
        """Allow the outstanding read to finish once response teardown owns it."""
        loop.call_soon_threadsafe(joining.set)
        result = original_wait(futures)
        joined.set()
        return result

    def block_next_read(name: str) -> None:
        """Pause the second trace read while the ZIP is sending the first."""
        if name != PREFIX + first:
            loop.call_soon_threadsafe(later_read.set)
            assert release.wait(2)

    async def send(message: Message) -> None:
        """Wait like a blocked connection once trace bytes have been produced."""
        if b"/atif/codex/aa.json" in message.get("body", b""):
            first_sent.set()
            await asyncio.Event().wait()

    async def receive() -> dict[str, Any]:
        """Deliver the disconnect after the first trace went out."""
        await allow_disconnect.wait()
        return {"type": "http.disconnect"}

    monkeypatch.setattr(workflow_archive, "wait", observe_join)
    bucket.before_read = block_next_read
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    path = f"/workflows/{WORKFLOW}/archive"
    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": [],
    }
    if cancel_request:
        scope["asgi"] = {"spec_version": "2.4"}
    request = asyncio.create_task(world.app(OWNER)(scope, receive, send))
    try:
        async with asyncio.timeout(2):
            await later_read.wait()
            await first_sent.wait()
            if cancel_request:
                request.cancel()
            else:
                allow_disconnect.set()
            await joining.wait()
            assert not request.done()
    finally:
        release.set()
        await asyncio.wait_for(
            asyncio.gather(request, return_exceptions=True), timeout=1
        )
    assert joined.is_set()
    assert request.cancelled() is cancel_request
    assert len(bucket.reads) <= 17  # The current chunk and at most 16 read ahead.
    if not cancel_request:
        assert request.result() is None


async def test_the_zip_has_every_file_that_is_kept(world: World) -> None:
    """Break: a run's, an upload's or the service's file left out or cut, or another
    workflow's put in."""
    files = _unzipped(await world.get())
    readme = files.pop("README.md").decode()
    about = json.loads(files.pop(f"uploads/{READY}/group.json"))
    assert files == {
        **{f"refinement/{name}": data for name, data in KEPT.items()},
        **{f"traces/{name}": data for name, data in TRACES.items()},
        f"uploads/{READY}/{LANE}/native.log": b"masked log",
    }
    assert (about["label"], about["status"]) == ("Tuesday", "ready")
    assert [lane["files"] for lane in about["lanes"]] == [[f"{LANE}/native.log"]]
    assert "# Night shift" in readme
    assert f"{RUN}: saved atif/ and live/ raw batches" in readme
    assert "still being converted:\n\n- Wednesday\n" in readme


async def test_no_cache_may_keep_the_download(world: World) -> None:
    """Break: a cache in front of the API stores the zip for the next caller."""
    assert (await world.get()).headers["cache-control"] == "private, no-store"


async def test_without_the_service_the_zip_says_nothing_of_refinement(
    world: World,
) -> None:
    """Break: a copy of the app that shows no refinement speaks of it here."""
    world.url = ""
    files = _unzipped(await world.get())
    assert f"traces/{RUN}/run.json" in files
    assert not [name for name in files if name.startswith("refinement/")]
    assert b"refine" not in files["README.md"].lower()
    assert world.asked == []


async def test_a_reader_gets_no_download(world: World) -> None:
    """Break: someone the workflow is shared with takes all of it along."""
    assert (await world.get(SHAREE)).status_code == 404
    assert world.asked == []


async def test_a_workflow_that_was_never_refined_downloads_and_says_so(
    world: World,
) -> None:
    """Break: a workflow the service has no row of can't be downloaded."""
    world.answers = {
        "/archive": lambda: httpx.Response(404, json={"error": "not_found"}),
        "": lambda: httpx.Response(200, json={"workflows": []}),
    }
    files = _unzipped(await world.get())
    assert f"traces/{RUN}/run.json" in files
    assert b"Nothing of it has been refined" in files["README.md"]


@pytest.mark.parametrize(
    "answers",
    [
        {"/archive": (404, {"error": "not_found"}), "": (200, HELD)},
        {"/archive": (404, {"error": "not_found"}), "": (503, {})},
        {"/archive": (503, {"error": "unavailable"})},
    ],
    ids=["an older service", "it can't say", "it can't send"],
)
async def test_no_download_starts_when_the_service_cant_give_its_part(
    world: World, answers: dict[str, tuple[int, dict[str, Any]]]
) -> None:
    """Break: the zip comes without the refinement, as if there was none."""
    world.answers = {
        path: lambda said=said: httpx.Response(said[0], json=said[1])
        for path, said in answers.items()
    }
    answer = await world.get()
    assert (answer.status_code, answer.json()["detail"]) == (
        503,
        "Refinement is unavailable. Try again later.",
    )


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (lambda: Body(_tar(KEPT)[:200_000], _broken), "peer closed connection"),
        (lambda: Body(_tar(KEPT), _broken), "peer closed connection"),
        (lambda: Body(_tar(KEPT, ended=False)), "stops before its end"),
        (lambda: Body(_tar({"../up.md": b"x"})), "outside its folder"),
    ],
    ids=["in a file", "after the last", "closed too early", "a name that climbs"],
)
async def test_a_service_that_breaks_off_breaks_the_download_off(
    world: World, body: Callable[[], Body], why: str
) -> None:
    """Break: the zip ends well without what the service didn't send."""
    sent = body()
    world.answers["/archive"] = lambda: httpx.Response(200, stream=sent)
    with pytest.raises(Exception, match=why):
        await world.get()
    assert sent.closed


async def test_a_run_removed_meanwhile_breaks_the_download_off(world: World) -> None:
    """Break: a file that went after the listing is left out of a zip that ends well."""
    sent = Body(_tar(KEPT), lambda: world.traces.delete_prefix(PREFIX))
    world.answers["/archive"] = lambda: httpx.Response(200, stream=sent)
    with pytest.raises(NamedObjectMissing):
        await world.get()


async def test_a_reader_who_leaves_ends_the_call_to_the_service(world: World) -> None:
    """Break: a thread and a connection stay with a service that sends no more."""
    sent = Body(_tar(KEPT)[:200_000], asyncio.Event().wait)
    world.answers["/archive"] = lambda: httpx.Response(200, stream=sent)
    asked = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict[str, Any]:
        """The request, then a reader who leaves once nothing more comes."""
        if asked:
            return asked.pop()
        await sent.waiting.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        """Take what comes."""

    path = f"/workflows/{WORKFLOW}/archive"
    scope = {"type": "http", "method": "GET", "path": path, "headers": []}
    async with asyncio.timeout(5):
        await world.app(OWNER)(scope | {"query_string": b""}, receive, send)
    assert sent.closed


async def test_a_plugin_runs_zip_still_leaves_out_what_is_gone(tmp_path: Path) -> None:
    """Break: the writer both share now fails a plugin run's download too."""
    files = LocalNamedObjectStore(tmp_path)
    await files.write("run/a.txt", b"a")
    made = b"".join(zipped_run_files(files, "run/", ["a.txt", "gone", "../b"], "r"))
    assert zipfile.ZipFile(io.BytesIO(made)).namelist() == ["r/a.txt"]


def _run_row(
    run_id: UUID,
    *,
    lane: str = "review",
    folder: str = "2026-12-24-ended",
    ended_at: datetime | None = NOW,
) -> TraceRun:
    """A `TraceRun` row for archive coverage tests."""
    return TraceRun(
        run_id=run_id,
        workflow_id=WORKFLOW,
        lane=lane,
        name=folder,
        folder=folder,
        started_at=NOW,
        last_event_at=NOW,
        ended_at=ended_at,
    )


def _session_row(
    session_id: UUID,
    run_id: UUID,
    cli_session_id: str,
    *,
    cli: str = "codex",
    last_batch: int = 1,
    ended_at: datetime | None = NOW,
) -> TraceSession:
    """A `TraceSession` row for archive coverage tests."""
    return TraceSession(
        session_id=session_id,
        run_id=run_id,
        cli=cli,
        cli_session_id=cli_session_id,
        last_batch=last_batch,
        step_count=last_batch,
        byte_count=10,
        metered_bytes=10,
        started_at=NOW,
        last_event_at=NOW,
        ended_at=ended_at,
    )


def _run_json(
    seats: list[dict[str, Any]], without_atif: list[dict[str, Any]] | None = None
) -> bytes:
    """Minimal `run.json` matching `ge_worker.run_save._summary`."""
    return json.dumps({"seats": seats, "without_atif": without_atif or []}).encode(
        "utf-8"
    )


async def _add_clean_world(tmp_path: Path) -> World:
    """A workflow with no default `TRACES` files, ready for run-specific fixtures."""
    world = World(tmp_path)
    await world.fill()
    await world.traces.delete_prefix(PREFIX)
    return world


async def test_covered_ended_session_skips_live_batches(tmp_path: Path) -> None:
    """Break: raw `live/` batches are still packed when `atif/` covers the session."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=100), UUID(int=101)
    run_dir = "review/2026-12-24-covered"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-covered"),
            _session_row(sid, run_id, "cli-1", last_batch=2),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-1", "atif": "atif/codex/cli-1.json", "batches": 2}
                ],
            }
        ]
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(
        f"{PREFIX}{run_dir}/atif/codex/cli-1.json", b'{"steps": []}'
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000002.jsonl", b"2\n"
    )

    files = _unzipped(await world.get())
    packed_traces = {name for name in files if name.startswith("traces/")}
    assert packed_traces == {
        f"traces/{run_dir}/run.json",
        f"traces/{run_dir}/atif/codex/cli-1.json",
    }
    readme = files["README.md"].decode()
    assert "(files: 2)" in readme
    assert f"{run_dir}: saved atif/" in readme


async def _move_fixture_to_gcs(world: World) -> _Bucket:
    """Serve the local fixture's exact stored trace paths from GCS."""
    bucket = _Bucket(
        {
            name.removeprefix(PREFIX): await world.traces.read(name)
            async for name in world.traces.names(PREFIX)
        }
    )
    world.traces = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    return bucket


@pytest.mark.parametrize("use_gcs", [False, True], ids=["local", "gcs"])
async def test_open_run_keeps_live_batches(tmp_path: Path, use_gcs: bool) -> None:
    """Break: an open run loses its `live/` batches even when `run.json` exists."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=110), UUID(int=111)
    run_dir = "review/2026-12-24-open"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-open", ended_at=None),
            _session_row(sid, run_id, "cli-open", last_batch=1, ended_at=None),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-open", "atif": "atif/codex/cli-open.json", "batches": 1}
                ],
            }
        ]
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-open.json", b"{}")
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )

    if use_gcs:
        await _move_fixture_to_gcs(world)
    files = _unzipped(await world.get())
    assert f"traces/{run_dir}/live/{sid}/batches/00000001.jsonl" in files
    assert f"traces/{run_dir}/atif/codex/cli-open.json" in files
    assert (
        f"{run_dir}: saved atif/ and live/ raw batches" in files["README.md"].decode()
    )


@pytest.mark.parametrize(
    ("manifest", "write_atif", "expected_form"),
    [
        (None, False, "live/ raw batches"),
        (b"{not-json", False, "live/ raw batches"),
        (b"[]", False, "live/ raw batches"),
        (
            _run_json(
                [
                    {
                        "cli": "codex",
                        "sessions": [
                            {
                                "id": "cli-u",
                                "atif": "atif/codex/missing.json",
                                "batches": 1,
                            }
                        ],
                    }
                ]
            ),
            False,
            "live/ raw batches",
        ),
        (
            _run_json(
                [
                    {
                        "cli": "codex",
                        "sessions": [
                            {"id": "cli-u", "atif": "../escape.json", "batches": 1}
                        ],
                    }
                ]
            ),
            False,
            "live/ raw batches",
        ),
    ],
    ids=["missing", "invalid-json", "non-dict", "missing-atif", "unsafe-atif"],
)
async def test_unsaved_or_unreadable_ended_run_keeps_live_batches(
    tmp_path: Path,
    manifest: bytes | None,
    write_atif: bool,
    expected_form: str,
) -> None:
    """Break: a missing, corrupt or mismatched `run.json` causes `live/` loss."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=120), UUID(int=121)
    run_dir = "review/2026-12-24-unsaved"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-unsaved"),
            _session_row(sid, run_id, "cli-u"),
        ]
    )
    if manifest is not None:
        await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    if write_atif:
        await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-u.json", b"{}")
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )

    files = _unzipped(await world.get())
    assert f"traces/{run_dir}/live/{sid}/batches/00000001.jsonl" in files
    assert f"{run_dir}: {expected_form}" in files["README.md"].decode()


@pytest.mark.parametrize("use_gcs", [False, True], ids=["local", "gcs"])
async def test_without_atif_session_keeps_live_batches(
    tmp_path: Path, use_gcs: bool
) -> None:
    """Break: a `without_atif` session (even also listed in `seats`) loses `live/`."""
    world = await _add_clean_world(tmp_path)
    run_id = UUID(int=130)
    covered, raw_only, listed_both = UUID(int=131), UUID(int=132), UUID(int=133)
    run_dir = "review/2026-12-24-partial"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-partial"),
            _session_row(covered, run_id, "cli-cov"),
            _session_row(raw_only, run_id, "cli-raw"),
            _session_row(listed_both, run_id, "cli-both"),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-cov", "atif": "atif/codex/cli-cov.json", "batches": 1},
                    {
                        "id": "cli-both",
                        "atif": "atif/codex/cli-both.json",
                        "batches": 1,
                    },
                ],
            }
        ],
        without_atif=[
            {"cli": "codex", "session": "cli-raw", "reason": "bad step"},
            {"cli": "codex", "session": "cli-both", "reason": "incomplete"},
        ],
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-cov.json", b"{}")
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-both.json", b"{}")
    for sid in (covered, raw_only, listed_both):
        await world.traces.write(
            f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
        )

    bucket = await _move_fixture_to_gcs(world) if use_gcs else None
    files = _unzipped(await world.get())
    assert f"traces/{run_dir}/live/{covered}/batches/00000001.jsonl" not in files
    assert f"traces/{run_dir}/live/{raw_only}/batches/00000001.jsonl" in files
    assert f"traces/{run_dir}/live/{listed_both}/batches/00000001.jsonl" in files
    assert f"traces/{run_dir}/atif/codex/cli-cov.json" in files
    assert (
        f"{run_dir}: saved atif/ and live/ raw batches" in files["README.md"].decode()
    )
    if bucket is not None:
        assert (
            f"{PREFIX}{run_dir}/live/{covered}/batches/00000001.jsonl"
            not in bucket.reads
        )


async def test_session_with_newer_batches_keeps_all_live_batches(
    tmp_path: Path,
) -> None:
    """Break: a session whose `last_batch` passed `batches` loses `live/`."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=140), UUID(int=141)
    run_dir = "review/2026-12-24-moved"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-moved"),
            _session_row(sid, run_id, "cli-m", last_batch=2),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-m", "atif": "atif/codex/cli-m.json", "batches": 1}
                ],
            }
        ]
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-m.json", b"{}")
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000002.jsonl", b"2\n"
    )

    files = _unzipped(await world.get())
    assert f"traces/{run_dir}/live/{sid}/batches/00000001.jsonl" in files
    assert f"traces/{run_dir}/live/{sid}/batches/00000002.jsonl" in files


async def test_batch_arriving_after_db_read_is_kept(tmp_path: Path) -> None:
    """Break: a batch numbered above `batches` is dropped by prefix match."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=150), UUID(int=151)
    run_dir = "review/2026-12-24-race"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-race"),
            _session_row(sid, run_id, "cli-r", last_batch=1),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-r", "atif": "atif/codex/cli-r.json", "batches": 1}
                ],
            }
        ]
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-r.json", b"{}")
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000002.jsonl", b"2\n"
    )

    files = _unzipped(await world.get())
    assert f"traces/{run_dir}/live/{sid}/batches/00000001.jsonl" not in files
    assert f"traces/{run_dir}/live/{sid}/batches/00000002.jsonl" in files


def _unzipped_run(answer: httpx.Response, run_id: UUID) -> dict[str, bytes]:
    """Every file of one run's zip, stripped of its `run-<id>/` root folder."""
    prefix = f"run-{run_id}/"
    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        return {
            info.filename.removeprefix(prefix): archive.read(info)
            for info in archive.infolist()
        }


async def test_single_run_archive_skips_covered_live_batches(tmp_path: Path) -> None:
    """Break: a single-run download packs covered `live/` batches or omits headers."""
    world = await _add_clean_world(tmp_path)
    run_id, other_run_id, sid = UUID(int=200), UUID(int=201), UUID(int=202)
    run_dir = "review/2026-12-24-one"
    other_dir = "review/2026-12-24-other"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-one"),
            _run_row(other_run_id, folder="2026-12-24-other"),
            _session_row(sid, run_id, "cli-one", last_batch=2),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-one", "atif": "atif/codex/cli-one.json", "batches": 2}
                ],
            }
        ]
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(
        f"{PREFIX}{run_dir}/atif/codex/cli-one.json", b'{"steps": []}'
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000002.jsonl", b"2\n"
    )
    await world.traces.write(f"{PREFIX}{other_dir}/run.json", b'{"other": true}')

    answer = await world.get_run(run_id)
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "private, no-store"
    assert (
        answer.headers["content-disposition"]
        == f'attachment; filename="run-{run_id}.zip"'
    )
    files = _unzipped_run(answer, run_id)
    readme = files.pop("README.md").decode()
    assert files == {
        "run.json": manifest,
        "atif/codex/cli-one.json": b'{"steps": []}',
    }
    assert "2026-12-24-one" in readme
    assert "Night shift" in readme
    assert "saved atif/" in readme
    assert world.asked == []


@pytest.mark.parametrize(
    ("ended_at", "last_batch", "without_atif", "expected_form"),
    [
        (None, 1, None, "saved atif/ and live/ raw batches"),
        (
            NOW,
            1,
            [{"cli": "codex", "session": "cli-x", "reason": "bad"}],
            "saved atif/ and live/ raw batches",
        ),
        (NOW, 2, None, "saved atif/ and live/ raw batches"),
    ],
    ids=["open-run", "without-atif", "moved-last-batch"],
)
async def test_single_run_archive_keeps_uncovered_live_batches(
    tmp_path: Path,
    ended_at: datetime | None,
    last_batch: int,
    without_atif: list[dict[str, Any]] | None,
    expected_form: str,
) -> None:
    """Break: an open, `without_atif` or moved-batch run loses `live/` batches."""
    world = await _add_clean_world(tmp_path)
    run_id, sid = UUID(int=210), UUID(int=211)
    run_dir = "review/2026-12-24-keep"
    world.rows.extend(
        [
            _run_row(run_id, folder="2026-12-24-keep", ended_at=ended_at),
            _session_row(sid, run_id, "cli-x", last_batch=last_batch),
        ]
    )
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-x", "atif": "atif/codex/cli-x.json", "batches": 1}
                ],
            }
        ],
        without_atif=without_atif,
    )
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", manifest)
    await world.traces.write(f"{PREFIX}{run_dir}/atif/codex/cli-x.json", b"{}")
    await world.traces.write(
        f"{PREFIX}{run_dir}/live/{sid}/batches/00000001.jsonl", b"1\n"
    )

    files = _unzipped_run(await world.get_run(run_id), run_id)
    assert f"live/{sid}/batches/00000001.jsonl" in files
    assert "atif/codex/cli-x.json" in files
    assert expected_form in files["README.md"].decode()


async def test_single_run_archive_refuses_sharee_and_missing_run(
    tmp_path: Path,
) -> None:
    """Break: a sharee downloads a run or a missing run does not return 404."""
    world = await _add_clean_world(tmp_path)
    run_id = UUID(int=220)
    world.rows.append(_run_row(run_id, folder="2026-12-24-priv"))
    assert (await world.get_run(run_id, SHAREE)).status_code == 404
    assert (await world.get_run(UUID(int=221), OWNER)).status_code == 404
    assert world.asked == []


async def test_single_run_archive_skips_refinement_service_when_down(
    tmp_path: Path,
) -> None:
    """Break: a single-run download fails when the refinement service returns 503."""
    world = await _add_clean_world(tmp_path)
    run_id = UUID(int=230)
    run_dir = "review/2026-12-24-noref"
    world.rows.append(_run_row(run_id, folder="2026-12-24-noref"))
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", b"{}")
    world.answers = {"/archive": lambda: httpx.Response(503, json={})}

    files = _unzipped_run(await world.get_run(run_id), run_id)
    assert files["run.json"] == b"{}"
    assert world.asked == []


async def test_single_run_archive_missing_file_breaks_off(tmp_path: Path) -> None:
    """Break: a missing run file yields a truncated zip instead of raising."""
    world = await _add_clean_world(tmp_path)
    run_id = UUID(int=240)
    run_dir = "review/2026-12-24-gone"
    world.rows.append(_run_row(run_id, folder="2026-12-24-gone"))
    await world.traces.write(f"{PREFIX}{run_dir}/run.json", b"{}")
    original_open = world.traces.open_read

    def vanish(name: str) -> Any:
        """Simulate the object disappearing between listing and zip read."""
        if name.endswith("/run.json"):
            raise NamedObjectMissing(name)
        return original_open(name)

    world.traces.open_read = vanish  # type: ignore[method-assign]
    with pytest.raises(NamedObjectMissing):
        await world.get_run(run_id)


async def test_single_run_archive_checks_listed_gcs_generation(
    tmp_path: Path,
) -> None:
    """Break: a replaced ATIF after listing is packed with the old run.json."""
    world = await _add_clean_world(tmp_path)
    run_id = UUID(int=250)
    run_dir = "review/2026-12-24-gen"
    other_dir = "review/2026-12-24-other"
    world.rows.append(_run_row(run_id, folder="2026-12-24-gen"))
    manifest = _run_json(
        [
            {
                "cli": "codex",
                "sessions": [
                    {"id": "cli-g", "atif": "atif/codex/cli-g.json", "batches": 1}
                ],
            }
        ]
    )
    atif_rel = f"{run_dir}/atif/codex/cli-g.json"
    other_rel = f"{other_dir}/run.json"
    bucket = _Bucket(
        {
            f"{run_dir}/run.json": manifest,
            atif_rel: b'{"steps": []}',
            other_rel: b"{}",
        }
    )
    store = GcsNamedObjectStore("traces", project="fixture", client=bucket)
    real_list = store.list_objects

    async def list_then_replace(prefix: str) -> Any:
        """Replace the ATIF generation right after listing completes."""
        entries = await real_list(prefix)
        bucket.generations[PREFIX + atif_rel] += 1
        return entries

    store.list_objects = list_then_replace  # type: ignore[method-assign]
    world.traces = store
    with pytest.raises(CorruptObject, match="atif/codex/cli-g.json"):
        await world.get_run(run_id)
    assert PREFIX + other_rel not in bucket.reads
    assert bucket.lookups == []


async def test_single_run_archive_closes_active_reader_on_disconnect() -> None:
    """Break: disconnecting mid-stream leaves the run archive generator open."""
    run_id = UUID(int=260)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    closed = threading.Event()
    release = threading.Event()

    class TrackedReader(io.RawIOBase):
        """Reader that signals start, waits, and records deterministic close."""

        def __init__(self) -> None:
            """Track whether the first chunk has been returned."""
            super().__init__()
            self._first = True

        def readable(self) -> bool:
            """Always readable."""
            return True

        def read(self, size: int = -1) -> bytes:
            """Yield one chunk, wait for disconnect, then return EOF."""
            if self._first:
                self._first = False
                loop.call_soon_threadsafe(started.set)
                return b"x" * 1024
            release.wait(timeout=2)
            return b""

        def close(self) -> None:
            """Record that the response closed the active handle."""
            closed.set()
            super().close()

    class TrackedStore:
        """Minimal store returning `TrackedReader`."""

        def open_read(self, name: str) -> io.RawIOBase:
            """Return a tracked reader for *name*."""
            return TrackedReader()

    archive = workflow_archive.RunArchive(
        run_id,
        WORKFLOW,
        "Night shift",
        "review",
        "2026-12-24-disc",
        "disc",
        f"{PREFIX}review/2026-12-24-disc/",
        ["run.json"],
    )
    response = workflow_archive.RunArchiveResponse(
        archive,
        cast(Any, TrackedStore()),
    )
    asked = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> dict[str, Any]:
        """Disconnect as soon as the first file read starts."""
        if asked:
            return asked.pop()
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: Any) -> None:
        """Release the blocked reader after the first body chunk is sent."""
        if message["type"] == "http.response.body":
            release.set()

    scope = {
        "type": "http",
        "method": "GET",
        "path": f"/workflows/{WORKFLOW}/runs/{run_id}/archive",
        "query_string": b"",
        "headers": [],
    }
    try:
        async with asyncio.timeout(5):
            await response(scope, receive, send)
    finally:
        release.set()
    assert closed.is_set()
    assert getattr(response, "_chunks", None) is not None
    assert response._chunks.gi_frame is None
