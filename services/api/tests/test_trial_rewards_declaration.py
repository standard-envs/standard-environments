"""The rewards read's opt-in declared grading method (STA-943), on a mocked session."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ge_api.deps import get_current_user, get_object_storage, get_session
from ge_api.routers import trials
from ge_api.services.authoring import MAX_FILE_BYTES
from ge_api.services.grading_declaration import (
    declared_grading_type,
    read_declared_grading_type,
)
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest
from ge_core.ports.identity import Principal, Role

USER = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)
CASES = json.loads(
    (
        Path(__file__).parent / "fixtures" / "declared_grading_type_cases.json"
    ).read_text()
)
TASK = uuid4()
FLAG = "?include_declared_grading_type=true"
ROW = SimpleNamespace(
    dimension="reward", value=0.5, status="scored", error=None, attempts=None, kind=None
)
WIRE_ROW = {
    "dimension": "reward",
    "value": 0.5,
    "status": "scored",
    "error": None,
    "attempts": None,
    "kind": None,
}
HYBRID = b'[metadata]\ngrading_type = "hybrid"\n'


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_reader_matches_the_web_reader_it_replaces(case: dict[str, Any]) -> None:
    """Each input reads exactly as the TypeScript reader read it at its capture."""
    assert declared_grading_type(case["input"]) == case["observed"]


class _Store:
    """Content-addressed blobs that record each read; *fail* replaces every read."""

    def __init__(
        self, blobs: dict[str, bytes], fail: BaseException | None = None
    ) -> None:
        """Hold *blobs* by digest."""
        self.blobs = blobs
        self.fail = fail
        self.reads: list[str] = []

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """The first *max_bytes* of one blob, as `ObjectStorage.get_prefix`."""
        self.reads.append(digest)
        if self.fail is not None:
            raise self.fail
        if digest not in self.blobs:
            raise FileNotFoundError(digest)
        return self.blobs[digest][:max_bytes]


def _bundle(files: dict[str, bytes]) -> tuple[str, dict[str, bytes]]:
    """A real layer manifest over *files*: its digest and every blob it names."""
    entries = [
        LayerEntry(path=path, digest=digest_bytes(data), size=len(data), mode=0o644)
        for path, data in files.items()
    ]
    manifest = encode_layer_manifest(entries)
    blobs = {digest_bytes(data): data for data in files.values()}
    blobs[digest_bytes(manifest)] = manifest
    return digest_bytes(manifest), blobs


def _session(archive_digest: str | None, *, visible: bool = True) -> SimpleNamespace:
    """A session with fixed reward rows whose task query sees one task or none."""
    task = SimpleNamespace(archive_digest=archive_digest) if visible else None
    return SimpleNamespace(
        scalars=AsyncMock(return_value=[ROW]),
        scalar=AsyncMock(return_value=task),
        close=AsyncMock(),
    )


async def _get(
    monkeypatch, session: SimpleNamespace, store: _Store, query: str = "", *, task=TASK
) -> httpx.Response:
    """GET one trial's rewards through the real router with its trial lookup patched."""
    monkeypatch.setattr(
        trials,
        "_get_visible_trial",
        AsyncMock(return_value=SimpleNamespace(task_id=task)),
    )
    app = FastAPI()
    app.include_router(trials.router)

    async def _user() -> Principal:
        """Return the test principal."""
        return USER

    async def _db():
        """Yield the mocked session."""
        yield session

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    app.dependency_overrides[get_object_storage] = lambda: store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(f"/trials/{uuid4()}/rewards{query}")


def test_the_contract_documents_the_opt_in_and_both_shapes() -> None:
    """The published operation explains the flag and lists the shape it selects."""
    app = FastAPI()
    app.include_router(trials.router)
    operation = app.openapi()["paths"]["/trials/{trial_id}/rewards"]["get"]
    (flag,) = [
        p
        for p in operation["parameters"]
        if p["name"] == "include_declared_grading_type"
    ]
    assert "declared grading method" in flag["description"]
    assert "plain array" in flag["description"]
    body = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert {"$ref": "#/components/schemas/TrialRewardsRead"} in body["anyOf"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "?include_declared_grading_type=false"])
async def test_default_rewards_stay_the_plain_array_with_no_task_read(
    monkeypatch, query: str
) -> None:
    """Without the opt-in the wire is the existing array and nothing reads the task."""
    digest, blobs = _bundle({"task.toml": HYBRID})
    session, store = _session(digest), _Store(blobs)
    response = await _get(monkeypatch, session, store, query)
    assert response.status_code == 200
    assert response.json() == [WIRE_ROW]
    session.scalar.assert_not_awaited()
    assert store.reads == []


@pytest.mark.asyncio
async def test_opt_in_wraps_the_rows_with_the_visible_task_declaration(
    monkeypatch,
) -> None:
    """The opted-in wire carries the same rows and the declared token, nothing else."""
    digest, blobs = _bundle({"task.toml": HYBRID, "instruction.md": b"# Task\n"})
    session, store = _session(digest), _Store(blobs)
    response = await _get(monkeypatch, session, store, FLAG)
    assert response.status_code == 200
    assert response.json() == {"rewards": [WIRE_ROW], "declared_grading_type": "hybrid"}
    assert store.reads == [digest, digest_bytes(HYBRID)]
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_withheld_task_never_reaches_storage(monkeypatch, caplog) -> None:
    """A task the viewer may not read is refused at its query: null, no read, no log."""
    digest, blobs = _bundle({"task.toml": HYBRID})
    session, store = _session(digest, visible=False), _Store(blobs)
    with caplog.at_level(logging.WARNING):
        response = await _get(monkeypatch, session, store, FLAG)
    assert response.json() == {"rewards": [WIRE_ROW], "declared_grading_type": None}
    assert store.reads == []
    assert caplog.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "files",
    [
        {"instruction.md": b"# Task\n"},
        {"task.toml": b'[metadata]\ngrading_type = "Hybrid"\n'},
        {"task.toml": b"\xff\xfe not utf-8"},
    ],
    ids=["no-task-toml", "unsupported-value", "not-utf-8"],
)
async def test_ordinary_absence_is_null_without_a_log(
    monkeypatch, caplog, files: dict[str, bytes]
) -> None:
    """A missing file, an unsupported value or undecodable bytes are plain absence."""
    digest, blobs = _bundle(files)
    with caplog.at_level(logging.WARNING):
        response = await _get(monkeypatch, _session(digest), _Store(blobs), FLAG)
    assert response.json() == {"rewards": [WIRE_ROW], "declared_grading_type": None}
    assert caplog.records == []


@pytest.mark.asyncio
async def test_oversized_task_toml_keeps_the_file_limit(monkeypatch) -> None:
    """A `task.toml` over the preview limit is refused before its bytes are read."""
    oversized = LayerEntry(
        path="task.toml", digest=digest_bytes(b"x"), size=MAX_FILE_BYTES + 1, mode=0o644
    )
    manifest = encode_layer_manifest([oversized])
    store = _Store({digest_bytes(manifest): manifest})
    response = await _get(monkeypatch, _session(digest_bytes(manifest)), store, FLAG)
    assert response.json()["declared_grading_type"] is None
    assert store.reads == [digest_bytes(manifest)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("archive", "fail", "logged"),
    [
        ("never-uploaded", None, "TaskTreeUnavailable"),
        ("absent", None, "TaskTreeUnavailable"),
        ("present", RuntimeError("gs://private-bucket/key denied"), "RuntimeError"),
    ],
)
async def test_operational_failure_keeps_rewards_and_logs_only_its_class(
    monkeypatch, caplog, archive: str, fail: BaseException | None, logged: str
) -> None:
    """An unreadable store is null plus one warning naming the error class, no text."""
    digest, blobs = _bundle({"task.toml": HYBRID})
    archive_digest = {"absent": digest_bytes(b"absent"), "present": digest}.get(archive)
    with caplog.at_level(logging.WARNING):
        response = await _get(
            monkeypatch, _session(archive_digest), _Store(blobs, fail), FLAG
        )
    assert response.status_code == 200
    assert response.json() == {"rewards": [WIRE_ROW], "declared_grading_type": None}
    (record,) = caplog.records
    assert record.getMessage() == f"declared grading method unreadable: {logged}"


@pytest.mark.asyncio
async def test_a_trial_without_a_task_reads_nothing(monkeypatch) -> None:
    """No task reference: null at once, with no task query."""
    session, store = _session(None), _Store({})
    response = await _get(monkeypatch, session, store, FLAG, task=None)
    assert response.json() == {"rewards": [WIRE_ROW], "declared_grading_type": None}
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", FLAG])
async def test_an_invisible_trial_is_still_404(monkeypatch, query: str) -> None:
    """The trial's own visibility decides first, opted in or not."""
    monkeypatch.setattr(
        trials,
        "_get_visible_trial",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="no trial")),
    )
    app = FastAPI()
    app.include_router(trials.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_session] = lambda: _session(None)
    app.dependency_overrides[get_object_storage] = lambda: _Store({})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/trials/{uuid4()}/rewards{query}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_cancellation_is_not_swallowed() -> None:
    """A cancelled request stays cancelled; only failures become a missing label."""
    digest, blobs = _bundle({"task.toml": HYBRID})
    store = _Store(blobs, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await read_declared_grading_type(_session(digest), store, USER, TASK)  # type: ignore[arg-type]
