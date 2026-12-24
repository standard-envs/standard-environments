"""What a workflow's owner downloads of it, and that no part passes for the whole."""

from __future__ import annotations

import asyncio
import io
import json
import tarfile
import zipfile
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from custom_benchmarks_unit_support import Scalars
from fastapi import FastAPI
from selected_reads_support import selected_rows

from ge_api import deps
from ge_api.db.tables import TraceFolder, TraceFolderShare, TraceGroup, TraceLane
from ge_api.db.tables.traces import TraceGroupStatus, TraceSource
from ge_api.routers import workflows
from ge_api.routers.settings import zipped_run_files
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectMissing
from ge_core.live_relay import workflow_prefix
from ge_core.ports.identity import Principal, Role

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
        self.traces = LocalNamedObjectStore(folder / "traces")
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
