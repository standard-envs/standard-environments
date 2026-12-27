"""Contributor registration for an existing, unmodified team package."""

from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from selected_reads_support import passes
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.deps import get_current_user, get_object_storage, get_session
from ge_api.main import _task_storage_unreachable
from ge_api.routers.tasks import router
from ge_api.services import launcher_input_registration as registration
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

_OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
_ID = UUID(int=1)
_START = "team/launcher/start.sh"
_TEAM = """
[[metadata.team.members]]
name = "blue"
model = "shared"
cli = "codex"
[[metadata.team.members]]
name = "green"
model = "shared"
cli = "codex"
[[metadata.team.members]]
name = "review"
model = "shared"
cli = "codex"
"""
_CREW = '{"a":{"model":"shared"},"b":{"model":"shared"},"review":{"model":"shared"}}'


async def _put(
    session: Mock,
    storage: ObjectStorage,
    body: dict[str, Any],
    principal: Principal = _OWNER,
) -> httpx.Response:
    """Call the mounted task router with an isolated session and store."""
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(TaskStorageUnreachable, _task_storage_unreachable)
    app.dependency_overrides = {
        get_session: lambda: session,
        get_object_storage: lambda: storage,
        get_current_user: lambda: principal,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.put(f"/tasks/{_ID}/launcher-inputs", json=body)


def _body(archive: str) -> dict[str, Any]:
    """Map the blue worker to an alias in a second file."""
    return {
        "task_id": str(_ID),
        "archive_digest": archive,
        "inputs": [
            {
                "path": "crew[1].json",
                "mirrors": ["copy[1].json"],
                "rosters": [
                    {
                        "location": [],
                        "name_key": None,
                        "members": {
                            "blue": {"name": "a", "fields": ["model", "reasoning"]}
                        },
                    }
                ],
            }
        ],
    }


def _version(archive: str | None) -> Task:
    """An older version with a different Harbor digest from its archive address."""
    return Task(
        task_id=_ID,
        org="acme",
        name="demo",
        version=1,
        contributor_id="owner",
        title="Demo",
        digest="sha256:" + "d" * 64,
        archive_digest=archive,
        superseded_by_task_id=UUID(int=2),
    )


@pytest.fixture
def package(tmp_path: Path) -> Path:
    """Keep bracketed paths next to a decoy that would match a glob."""
    root = tmp_path / "task"
    (root / _START).parent.mkdir(parents=True)
    (root / _START).write_text("# inert")
    (root / "task.toml").write_text(_TEAM)
    (root / "crew[1].json").write_text(_CREW)
    (root / "copy[1].json").write_text(_CREW)
    (root / "crew1.json").write_text("{}")
    return root


async def test_bind_existing_version(
    package: Path, bundle_storage: ObjectStorage
) -> None:
    """Bind only the selected older version after returning the connection."""
    archive = (await bundle_storage.put_dir_layered(package)).digest
    task = _version(archive)
    session = Mock(spec=AsyncSession)
    session.scalar.side_effect = [task, _ID]
    body = _body(archive)
    prefix = bundle_storage.get_prefix

    async def read(digest: str, size: int) -> bytes:
        """Ensure the session was released before the first storage read."""
        session.close.assert_awaited_once()
        assert session.scalar.await_count == 1
        return await prefix(digest, size)

    access = Task.visibility == TaskVisibility.PRIVATE
    with (
        patch.object(bundle_storage, "get_prefix", read),
        patch.object(registration, "visible_to", return_value=access) as visible,
    ):
        response = await _put(session, bundle_storage, body)
    assert response.status_code == 204, response.text
    assert response.content == b""
    visible.assert_called_once_with(_OWNER)
    query, update = [call.args[0] for call in session.scalar.await_args_list]
    assert query.whereclause.compare(sa.and_(Task.task_id == _ID, access))
    assert update.whereclause.compare(
        sa.and_(
            Task.task_id == _ID,
            access,
            Task.contributor_id == "owner",
            Task.archive_digest == archive,
            Task.launcher_input_declaration.is_(None),
        )
    )
    assert update.compile().params["launcher_input_declaration"] == body
    task.visibility = TaskVisibility.PRIVATE
    assert passes(task, query) and passes(task, update)
    task.visibility = TaskVisibility.SHARED
    assert not passes(task, query) and not passes(task, update)


@pytest.mark.parametrize("stale", [False, True])
async def test_conditional_write(
    package: Path, bundle_storage: ObjectStorage, stale: bool
) -> None:
    """Recheck each predicate against changed rows and handle a lost update."""
    archive = (await bundle_storage.put_dir_layered(package)).digest
    task = _version(archive)
    old = _body("sha256:" + "a" * 64) if stale else None
    task.launcher_input_declaration = old
    owner = Principal(user_id="owner", role=Role.ADMIN)
    session = Mock(spec=AsyncSession)
    session.scalar.side_effect = [task, None]
    response = await _put(session, bundle_storage, _body(archive), owner)
    assert response.status_code == 409
    update = session.scalar.await_args.args[0]
    assert isinstance(update, sa.Update)
    assert passes(task, update)
    for key, value in [
        ("task_id", UUID(int=2)),
        ("contributor_id", "other"),
        ("archive_digest", "sha256:" + "b" * 64),
        ("launcher_input_declaration", _body("sha256:" + "c" * 64)),
    ]:
        changed = _version(archive)
        changed.launcher_input_declaration = old
        setattr(changed, key, value)
        assert not passes(changed, update), key


@pytest.mark.parametrize("case", ["missing", "no archive", "stranger", "admin"])
async def test_hidden_before_storage(case: str) -> None:
    """An admin cannot register another contributor's launcher."""
    archive = "sha256:" + "a" * 64
    task = _version(None if case == "no archive" else archive)
    principal = (
        _OWNER
        if case in {"missing", "no archive"}
        else Principal(
            user_id="other", role=Role.ADMIN if case == "admin" else Role.CONTRIBUTOR
        )
    )
    session = Mock(spec=AsyncSession)
    session.scalar.return_value = None if case == "missing" else task
    response = await _put(session, Mock(spec=ObjectStorage), _body(archive), principal)
    assert response.status_code == 404
    session.scalar.assert_awaited_once()
    session.close.assert_not_awaited()


@pytest.mark.parametrize(
    "case", ["repeat", "conflict", "wrong version", "wrong archive", "unrecognized"]
)
async def test_protect_binding(case: str) -> None:
    """Never overwrite the current declaration, including one from authored metadata."""
    archive = "sha256:" + "a" * 64
    task = _version(archive)
    body = _body(archive)
    if case == "wrong version":
        body["task_id"] = str(UUID(int=2))
    elif case == "wrong archive":
        body["archive_digest"] = "sha256:" + "b" * 64
    elif case == "unrecognized":
        task.launcher_input_declaration = {"archive_digest": "sha256:" + "c" * 64}
    else:
        task.launcher_input_declaration = deepcopy(body)
        if case == "conflict":
            body["inputs"][0]["rosters"][0]["members"]["blue"]["name"] = "b"
    session = Mock(spec=AsyncSession)
    session.scalar.return_value = task
    response = await _put(session, Mock(spec=ObjectStorage), body)
    assert response.status_code == (204 if case == "repeat" else 409)
    session.scalar.assert_awaited_once()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing launcher", 404),
        ("legacy", 404),
        ("different mirror", 409),
        ("missing row", 409),
        ("unknown field", 409),
        ("ambiguous", 409),
        ("nested", 204),
        ("malformed", 422),
        ("outage", 503),
        ("missing object", 409),
    ],
)
async def test_check_declared_files(
    package: Path, bundle_storage: ObjectStorage, case: str, expected: int
) -> None:
    """Check the named rows and mirrors and keep a storage outage distinct."""
    if case == "missing launcher":
        (package / _START).unlink()
    if case == "different mirror":
        (package / "copy[1].json").write_text(_CREW + " ")
    row = '[[group.seats]]\nid="w"\nmodel="shared"\n'
    (package / "params.toml").write_text(row * 2 if case == "ambiguous" else row)
    put = bundle_storage.put_dir if case == "legacy" else bundle_storage.put_dir_layered
    archive = (await put(package)).digest
    body = _body(archive)
    member = body["inputs"][0]["rosters"][0]["members"]["blue"]
    if case == "missing row":
        member["name"] = "absent"
    if case == "unknown field":
        member["fields"].append("command")
    if case == "malformed":
        body["command"] = "forbidden"
    if case in {"nested", "ambiguous"}:
        body["inputs"].append(
            {
                "path": "params.toml",
                "rosters": [
                    {
                        "location": ["group", "seats"],
                        "name_key": "id",
                        "members": {"blue": {"name": "w", "fields": ["model"]}},
                    }
                ],
            }
        )
    if case in {"outage", "missing object"}:
        store = Mock(spec=ObjectStorage)
        store.get_prefix = AsyncMock(
            side_effect=TimeoutError if case == "outage" else FileNotFoundError
        )
        store.is_transient.return_value = case == "outage"
        bundle_storage = store
    session = Mock(spec=AsyncSession)
    session.scalar.side_effect = [_version(archive), _ID]
    response = await _put(session, bundle_storage, body)
    assert response.status_code == expected, response.text
    assert session.scalar.await_count == {422: 0, 204: 2}.get(expected, 1)
