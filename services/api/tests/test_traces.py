"""Authorization, playback and retention for uploaded trace groups."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from refinement_store_support import Store
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateIndex, CreateTable

from ge_api import deps
from ge_api.db.base import Base
from ge_api.db.tables import (
    TraceFolder,
    TraceGroup,
    TraceGroupStatus,
    TraceLane,
    TraceRun,
    TraceSource,
)
from ge_api.db.tables.gateway_routes import GatewayCallWork
from ge_api.routers import traces, workflows
from ge_api.services import traces as trace_service
from ge_api.services.content_store_sweep import digest_check_columns
from ge_api.services.gateway_cleanup import DISCARD_KEY
from ge_api.services.live_changes import readable_subjects
from ge_api.services.trial_display import MAX_PLAYBACK_BYTES
from ge_api.settings import ApiSettings
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

FOLDER_ID = UUID(int=1)
GROUP_ID = UUID(int=2)
LEAD_ID = UUID(int=3)
CHILD_ID = UUID(int=4)
LEAF_ID = UUID(int=5)
NOW = datetime(2026, 12, 3, tzinfo=UTC)
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
NATIVE_DIGEST = "sha256:" + "a" * 64
ATIF_DIGEST = "sha256:" + "b" * 64
MANIFEST_DIGEST = "sha256:" + "c" * 64


def _folder() -> TraceFolder:
    """Build a stored trace folder without a database."""
    return TraceFolder(
        folder_id=FOLDER_ID,
        owner_id=OWNER.user_id,
        name="Workflow",
        created_at=NOW,
    )


def _group() -> TraceGroup:
    """Build an already converted group with a pending manifest for retention tests."""
    return TraceGroup(
        group_id=GROUP_ID,
        folder_id=FOLDER_ID,
        label="Agent team",
        source=TraceSource.CODEX,
        status=TraceGroupStatus.READY,
        failure=None,
        upload_manifest_digest=MANIFEST_DIGEST,
        uploaded_at=NOW,
        byte_count=180,
        lane_count=3,
    )


def _lane(
    lane_id: UUID = LEAD_ID,
    parent_lane_id: UUID | None = None,
    depth: int = 0,
    atif_digest: str | None = ATIF_DIGEST,
) -> TraceLane:
    """Build one stored lane with a masked native and optionally converted log."""
    return TraceLane(
        lane_id=lane_id,
        group_id=GROUP_ID,
        parent_lane_id=parent_lane_id,
        agent_id=str(lane_id),
        harness="codex",
        native_digest=NATIVE_DIGEST,
        atif_digest=atif_digest,
        event_count=1,
        started_at=NOW,
        ended_at=NOW,
        depth=depth,
    )


def _sql(statement: sa.ClauseElement) -> str:
    """Compile the actual query with a visible principal and folder identity."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _executed(session: AsyncMock) -> list[str]:
    """Every statement the mocked session executed, compiled, in order."""
    return [_sql(call.args[0]) for call in session.execute.await_args_list]


def _writes(session: AsyncMock) -> list[str]:
    """The executed statements other than queued live notices."""
    return [sql for sql in _executed(session) if "pg_notify" not in sql]


def _assert_folder_visibility(statement: sa.Select, principal: Principal) -> None:
    """Operators must match the owner. For other readers verify the correlated grant."""
    sql = _sql(statement)
    assert f"trace_folders.owner_id = '{principal.user_id}'" in sql
    if principal.role in (Role.ADMIN, Role.DEV):
        assert "trace_folder_shares" not in sql
        return
    assert " OR (EXISTS (" in sql
    assert "FROM trace_folder_shares WHERE" in sql
    assert "trace_folder_shares.folder_id = trace_folders.folder_id" in sql
    assert f"trace_folder_shares.user_id = '{principal.user_id}'" in sql


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_operator_cannot_read_a_trace_group_even_with_a_share(role: Role) -> None:
    """A share cannot override the operator refusal or cause a lane lookup."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_group(), None]
    session.scalars.return_value = [_lane()]
    await traces.get_trace_group(SHAREE, session, GROUP_ID)
    _assert_folder_visibility(session.scalar.await_args.args[0], SHAREE)
    principal = Principal(user_id=SHAREE.user_id, role=role)
    with pytest.raises(HTTPException) as refused:
        await traces.get_trace_group(principal, session, GROUP_ID)

    assert refused.value.status_code == 404
    _assert_folder_visibility(session.scalar.await_args.args[0], principal)
    session.scalars.assert_awaited_once()


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_operator_lists_own_folders_and_cannot_open_another(role: Role) -> None:
    """An operator can start empty and can list their own folders only."""
    session = AsyncMock(spec=AsyncSession)
    principal = Principal(user_id=OWNER.user_id, role=role)
    session.scalars.side_effect = [[], [_folder()]]
    assert await traces.list_trace_folders(principal, session) == []
    (folder,) = await traces.list_trace_folders(principal, session)
    assert folder.folder_id == FOLDER_ID
    _assert_folder_visibility(session.scalars.await_args.args[0], principal)
    session.scalar.return_value = None
    with pytest.raises(HTTPException) as refused:
        await traces.get_trace_folder(
            principal, session, ApiSettings.model_construct(), UUID(int=42)
        )
    assert refused.value.status_code == 404
    _assert_folder_visibility(session.scalar.await_args.args[0], principal)
    assert session.scalars.await_count == 2


@pytest.mark.parametrize(
    ("reader", "opens"),
    [
        (Principal(user_id="admin", role=Role.ADMIN), True),
        (Principal(user_id="developer", role=Role.DEV), False),
        (SHAREE, False),
    ],
    ids=["admin", "dev", "other"],
)
async def test_the_collected_refinement_sessions_are_nobodys_workflow(
    reader: Principal, opens: bool
) -> None:
    """They are other people's work: an admin opens them by their id alone, so nothing
    that offers a person's own workflows, refinement's pages included, has them."""
    collected, own = _folder(), _folder()
    collected.owner_id, collected.keeps_refinement = None, True
    own.folder_id, own.owner_id = UUID(int=7), reader.user_id
    session = cast(AsyncSession, Store(collected, own))

    assert await trace_service.list_trace_folders(session, reader) == [own]
    assert await trace_service.readable_workflow_owners(session, reader) == [
        (reader.user_id, own.folder_id)
    ]
    opened = await trace_service.readable_trace_folders(session, reader, {FOLDER_ID})
    assert opened == ({FOLDER_ID} if opens else set())


async def test_removing_a_workflow_tells_the_page_its_kept_runs_go_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admin's open list of the collected sessions would keep runs that are gone."""
    monkeypatch.setattr(trace_service, "notify_trace_folder", tell := AsyncMock())
    session, kept_in = AsyncMock(spec=AsyncSession), UUID(int=9)
    session.scalars.side_effect = [[], [kept_in]]
    await trace_service.remove_trace_folder(session, FOLDER_ID)
    tell.assert_awaited_once_with(session, kept_in)
    (delete,) = _writes(session)
    assert delete.startswith("DELETE FROM trace_folders ")


async def test_folder_list_is_scoped_to_owner_or_share() -> None:
    """The list query includes both ways the principal can read a folder."""
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [_folder()]

    await trace_service.list_trace_folders(session, OWNER)

    _assert_folder_visibility(session.scalars.await_args.args[0], OWNER)


async def test_folder_detail_withholds_group_manifest() -> None:
    """Folder detail can show the group's summary without exposing the CAS root."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = [_group()]
    session.execute.return_value = SimpleNamespace(one_or_none=lambda: None, all=list)

    folder = await traces.get_trace_folder(
        principal=SHAREE,
        session=session,
        config=ApiSettings.model_construct(),
        folder_id=FOLDER_ID,
    )

    _assert_folder_visibility(session.scalar.await_args.args[0], SHAREE)
    group_query = session.scalars.await_args.args[0]
    assert f"trace_groups.folder_id = '{FOLDER_ID}'" in _sql(group_query)
    (group,) = folder.model_dump()["groups"]
    assert group["group_id"] == GROUP_ID
    assert "upload_manifest_digest" not in group


async def test_sharee_reads_nested_lane_tree_without_storage_digests() -> None:
    """Out-of-order lanes nest by parent, and metadata withholds CAS addresses."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _group()
    session.scalars.return_value = [
        _lane(LEAF_ID, CHILD_ID, 2),
        _lane(CHILD_ID, LEAD_ID, 1),
        _lane(),
    ]

    group = await traces.get_trace_group(
        principal=SHAREE, session=session, group_id=GROUP_ID
    )

    group_query = session.scalar.await_args.args[0]
    _assert_folder_visibility(group_query, SHAREE)
    assert f"trace_groups.group_id = '{GROUP_ID}'" in _sql(group_query.whereclause)
    lane_query = session.scalars.await_args.args[0]
    assert f"trace_lanes.group_id = '{GROUP_ID}'" in _sql(lane_query.whereclause)
    data = json.loads(bytes(group.body))
    (lead,) = data["lanes"]
    (child,) = lead["children"]
    (leaf,) = child["children"]
    assert (lead["lane_id"], child["lane_id"], leaf["lane_id"]) == (
        str(LEAD_ID),
        str(CHILD_ID),
        str(LEAF_ID),
    )
    assert leaf["children"] == []
    assert "upload_manifest_digest" not in data
    for lane in (lead, child, leaf):
        assert {"native_digest", "atif_digest"}.isdisjoint(lane)


async def test_a_revoked_share_is_rechecked_before_reading_lanes() -> None:
    """An unchanged principal must pass the current folder grant on every read."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_group(), None]
    session.scalars.return_value = [_lane()]

    await traces.get_trace_group(principal=SHAREE, session=session, group_id=GROUP_ID)
    with pytest.raises(HTTPException) as refused:
        await traces.get_trace_group(
            principal=SHAREE, session=session, group_id=GROUP_ID
        )

    assert refused.value.status_code == 404
    for lookup in session.scalar.await_args_list:
        _assert_folder_visibility(lookup.args[0], SHAREE)
    assert session.scalar.await_count == 2
    assert session.scalars.await_count == 1


async def test_sharee_cannot_delete_a_group() -> None:
    """The write lookup needs folder ownership, even for an existing sharee."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None

    with pytest.raises(trace_service.TraceNotFound):
        await trace_service.delete_trace_group(session, SHAREE, GROUP_ID)

    lookup = session.scalar.await_args.args[0]
    assert lookup.whereclause is not None
    where = _sql(lookup.whereclause)
    assert f"trace_folders.owner_id = '{SHAREE.user_id}'" in where
    assert "trace_folder_shares" not in where
    session.delete.assert_not_awaited()
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("rename", [False, True])
async def test_duplicate_folder_name_is_a_conflict(rename: bool) -> None:
    """The database's uniqueness check decides both create and rename races."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.flush.side_effect = IntegrityError(
        "insert/update folder",
        {},
        RuntimeError('violates unique constraint "uq_trace_folders_owner_id_name"'),
    )
    body = traces.TraceFolderNameWrite(name="Workflow")

    with pytest.raises(HTTPException) as refused:
        if rename:
            await traces.rename_trace_folder(OWNER, session, FOLDER_ID, body)
        else:
            await traces.create_trace_folder(OWNER, session, body)

    assert refused.value.status_code == 409
    assert refused.value.detail == "you already have a workflow with that name"


@pytest.mark.parametrize("rename", [False, True])
async def test_trace_folder_name_writes_trim_whitespace(
    rename: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Creation and rename pass the shared model's trimmed name to persistence."""
    session = AsyncMock(spec=AsyncSession)
    mutation = AsyncMock(return_value=_folder())
    method = "rename_trace_folder" if rename else "create_trace_folder"
    monkeypatch.setattr(trace_service, method, mutation)
    body = traces.TraceFolderNameWrite(name=" \tWorkflow\n ")

    if rename:
        await traces.rename_trace_folder(OWNER, session, FOLDER_ID, body)
        mutation.assert_awaited_once_with(session, OWNER, FOLDER_ID, "Workflow")
    else:
        await traces.create_trace_folder(OWNER, session, body)
        mutation.assert_awaited_once_with(session, OWNER, "Workflow")


@pytest.mark.parametrize("name", ["", " ", "\t\r\n", "\u2003"])
def test_trace_folder_name_writes_refuse_empty_after_trimming(name: str) -> None:
    """Blank folder names fail the shared create and rename request model."""
    with pytest.raises(ValidationError) as refused:
        traces.TraceFolderNameWrite(name=name)

    assert refused.value.errors()[0]["loc"] == ("name",)


def test_trace_folder_name_validation_preserves_the_request_schema() -> None:
    """Whitespace validation does not add folder-specific admission limits."""
    schema = traces.TraceFolderNameWrite.model_json_schema()

    assert schema["properties"] == {"name": {"title": "Name", "type": "string"}}
    assert schema["required"] == ["name"]
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("role", list(Role))
async def test_create_folder_sets_owner_and_name_before_flushing(role: Role) -> None:
    """A successful create persists the caller's private folder through flush."""
    session = AsyncMock(spec=AsyncSession)

    principal = Principal(user_id=SHAREE.user_id, role=role)
    folder = await trace_service.create_trace_folder(session, principal, "New folder")

    session.add.assert_called_once_with(folder)
    assert (folder.owner_id, folder.name) == (SHAREE.user_id, "New folder")
    session.flush.assert_awaited_once_with()


async def test_rename_folder_updates_the_owned_row_and_flushes() -> None:
    """A successful rename changes the owner's row and flushes its new name."""
    session = AsyncMock(spec=AsyncSession)
    folder = _folder()
    session.scalar.return_value = folder

    renamed = await trace_service.rename_trace_folder(
        session, OWNER, FOLDER_ID, "Renamed folder"
    )

    assert renamed is folder
    assert (folder.owner_id, folder.name) == (OWNER.user_id, "Renamed folder")
    lookup = session.scalar.await_args.args[0]
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in _sql(lookup)
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in _sql(lookup)
    session.flush.assert_awaited_once_with()


@pytest.mark.parametrize("delete_folder", [False, True])
async def test_delete_records_cas_roots_before_the_database_cascade(
    delete_folder: bool,
) -> None:
    """Both ways to remove a group atomically retain its manifest and lane formats."""
    session = AsyncMock(spec=AsyncSession)
    lane_rows = [_lane(), _lane(CHILD_ID, LEAD_ID, 1, atif_digest=None)]
    if delete_folder:
        session.scalars.side_effect = [[_group()], lane_rows, []]
        await trace_service.remove_trace_folder(session, FOLDER_ID)
        table, key, row_id = "trace_folders", "folder_id", FOLDER_ID
    else:
        session.scalar.side_effect = [FOLDER_ID, _folder(), _group()]
        session.scalars.return_value = lane_rows
        await trace_service.delete_trace_group(session, OWNER, GROUP_ID)
        table, key, row_id = "trace_groups", "group_id", GROUP_ID

    (record, delete) = [
        sql
        for sql in _writes(session)
        if sql.startswith(("INSERT INTO deleted_analysis_trees ", "DELETE "))
    ]
    assert record.startswith("INSERT INTO deleted_analysis_trees ")
    for digest in (MANIFEST_DIGEST, NATIVE_DIGEST, ATIF_DIGEST):
        assert record.count(f"'{digest}'") == 1
    assert "ON CONFLICT (manifest_digest) DO UPDATE SET deleted_at" in record
    assert delete == f"DELETE FROM {table} WHERE {table}.{key} = '{row_id}'"
    lanes = next(
        sql
        for call in session.scalars.await_args_list
        if "FROM trace_lanes" in (sql := _sql(call.args[0]))
    )
    assert "FOR UPDATE" in lanes
    session.commit.assert_not_awaited()


def _links_that_deleting_empties() -> set[str]:
    """The columns outside a workflow's own rows that its deletion sets to NULL."""
    own = {"trace_folders"}
    links: set[tuple[str, str]] = set()
    while True:
        into = {
            (table.name, key.parent.name, key.ondelete)
            for table in Base.metadata.tables.values()
            for key in table.foreign_keys
            if key.column.table.name in own
        }
        grown = own | {table for table, _, how in into if how == "CASCADE"}
        links = {(table, column) for table, column, how in into if how == "SET NULL"}
        if grown == own:
            return {f"{t}.{column}" for t, column in links if t not in own}
        own = grown


async def test_closing_empties_every_link_that_deleting_empties() -> None:
    """A kept workflow has to look deleted to every row that outlives it, so a new link
    has to be emptied as well. A key is revoked, and keeps the name of its workflow."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = []

    await trace_service.delete_trace_folder(session, OWNER, FOLDER_ID)

    writes = _writes(session)
    emptied = {
        f"{found[1]}.{found[2]}": sql
        for sql in writes
        if (found := re.match(r"UPDATE (\w+) SET (\w+)=NULL WHERE", sql))
    }
    assert emptied.keys() == _links_that_deleting_empties() - {"api_keys.workflow_id"}
    assert all(f"'{FOLDER_ID}'" in sql for sql in emptied.values())
    assert not [sql for sql in writes if sql.startswith("DELETE FROM trace_folders ")]
    assert writes[-1] == (
        "UPDATE trace_folders SET owner_id=NULL, "
        "former_owner_id=trace_folders.owner_id "
        f"WHERE trace_folders.folder_id = '{FOLDER_ID}'"
    )


async def test_deleting_a_workflow_stops_its_keys() -> None:
    """Each live key of the workflow is revoked, with its owner's event."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = []
    session.execute.side_effect = lambda statement: (
        [("abc123", OWNER.user_id), ("def456", OWNER.user_id)]
        if statement.is_update
        else None
    )

    await trace_service.delete_trace_folder(session, OWNER, FOLDER_ID)

    (stop,) = [sql for sql in _writes(session) if sql.startswith("UPDATE api_keys ")]
    assert stop == (
        "UPDATE api_keys SET revoked_at=now() "
        f"WHERE api_keys.workflow_id = '{FOLDER_ID}' AND api_keys.revoked_at IS NULL "
        "RETURNING api_keys.prefix, api_keys.user_id"
    )
    (events,) = session.add_all.call_args.args
    assert [(e.prefix, e.user_id, e.action, e.actor) for e in events] == [
        ("abc123", OWNER.user_id, "revoked", "owner"),
        ("def456", OWNER.user_id, "revoked", "owner"),
    ]


async def test_deleting_a_workflow_dates_its_removal_and_wakes_the_worker() -> None:
    """In the deletion's own transaction, so neither is without the other: what the
    refinement service holds goes 30 days on, and its jobs are stopped now."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = []

    await trace_service.delete_trace_folder(session, OWNER, FOLDER_ID)

    (dated,) = [
        call.args[0]
        for call in session.execute.await_args_list
        if call.args[0].is_insert
    ]
    assert dated.table.name == "data_removals"
    (row,) = dated.compile(dialect=postgresql.dialect()).statement._multi_values[0]
    values = {column.key: value for column, value in row.items()}
    assert (values["owner_id"], values["workflow_id"], values["name"]) == (
        OWNER.user_id,
        FOLDER_ID,
        "Workflow",
    )
    assert _sql(values["remove_at"]) == "now() + make_interval(secs=>2592000.0)"
    wake = "SELECT pg_notify('ge_worker_queues', 'queue:data-removals') "
    executed = _executed(session)
    assert any(sql.startswith(wake) for sql in executed)
    assert any(f"refinement_evals:{OWNER.user_id}" in sql for sql in executed)


async def test_a_deleted_workflows_database_passwords_leave_the_vault() -> None:
    """At once, though its traces are kept, and with the rows that name them."""
    session = AsyncMock(spec=AsyncSession)
    session.sync_session = SimpleNamespace(info={})
    session.scalar.return_value = _folder()
    session.scalars.return_value = ["file:whole", "file:lane"]

    await trace_service.delete_trace_folder(session, OWNER, FOLDER_ID)

    assert _sql(session.scalars.await_args.args[0]) == (
        "DELETE FROM workflow_databases "
        f"WHERE workflow_databases.workflow_id = '{FOLDER_ID}' "
        "RETURNING workflow_databases.secret_ref"
    )
    assert session.sync_session.info == {DISCARD_KEY: ["file:whole", "file:lane"]}


async def test_share_and_unshare_target_the_exact_folder_and_user() -> None:
    """Grant and revoke a reader independently from other folders and users."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_folder(), Role.CONTRIBUTOR, _folder()]

    await trace_service.share_trace_folder(session, OWNER, FOLDER_ID, SHAREE.user_id)
    await trace_service.unshare_trace_folder(session, OWNER, FOLDER_ID, SHAREE.user_id)

    owner_lookup, recipient_lookup, revoke_lookup = session.scalar.await_args_list
    assert _sql(recipient_lookup.args[0]) == (
        "SELECT users.role FROM users "
        f"WHERE users.user_id = '{SHAREE.user_id}' FOR SHARE"
    )
    for call in (owner_lookup, revoke_lookup):
        lookup = _sql(call.args[0])
        assert f"trace_folders.owner_id = '{OWNER.user_id}'" in lookup
        assert f"trace_folders.folder_id = '{FOLDER_ID}'" in lookup
        assert "FOR UPDATE" in lookup
    (grant, revoke) = _writes(session)
    assert f"VALUES ('{FOLDER_ID}', '{SHAREE.user_id}')" in grant
    assert "ON CONFLICT (folder_id, user_id) DO NOTHING" in grant
    assert f"trace_folder_shares.folder_id = '{FOLDER_ID}'" in revoke
    assert f"trace_folder_shares.user_id = '{SHAREE.user_id}'" in revoke


def _sharee() -> SimpleNamespace:
    """A sharee account row with the public fields the share list returns."""
    return SimpleNamespace(
        user_id=SHAREE.user_id,
        email="sharee@example.com",
        display_name="Sharee",
    )


async def test_list_trace_folder_shares_returns_owner_only_sharees() -> None:
    """A folder's owner reads its sharees; the lookup does not lock the folder."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = FOLDER_ID
    session.scalars.return_value = [_sharee()]
    app = FastAPI()
    app.include_router(traces.router)
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    app.dependency_overrides[deps.get_session] = lambda: session

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/trace-folders/{FOLDER_ID}/shares")

    assert response.status_code == 200
    assert response.json() == [
        {
            "user_id": SHAREE.user_id,
            "email": "sharee@example.com",
            "display_name": "Sharee",
        }
    ]
    owner_lookup = _sql(session.scalar.await_args.args[0])
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in owner_lookup
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in owner_lookup
    assert "FOR UPDATE" not in owner_lookup
    assert "trace_folder_shares" not in owner_lookup
    share_query = _sql(session.scalars.await_args.args[0])
    assert f"trace_folder_shares.folder_id = '{FOLDER_ID}'" in share_query
    assert "ORDER BY users.email, users.user_id" in share_query


@pytest.mark.parametrize(
    "principal",
    [
        SHAREE,
        Principal(user_id="operator", role=Role.ADMIN),
        Principal(user_id="stranger", role=Role.CONTRIBUTOR),
    ],
)
async def test_list_trace_folder_shares_refuses_non_owners(
    principal: Principal,
) -> None:
    """A sharee, operator or stranger gets the same 404 as the other owner routes."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None

    with pytest.raises(HTTPException) as refused:
        await traces.list_trace_folder_shares(principal, session, FOLDER_ID)

    assert refused.value.status_code == 404
    assert refused.value.detail == "Trace not found"
    session.scalars.assert_not_awaited()


@pytest.mark.parametrize("email", ["sharee@example.com", " Sharee@Example.com "])
async def test_share_folder_by_email_resolves_recipient_and_grants(
    email: str,
) -> None:
    """A trimmed exact email is resolved through the benchmark sharing lookup."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_folder(), Role.CONTRIBUTOR]
    session.scalars.return_value = [_sharee()]
    app = FastAPI()
    app.include_router(traces.router)
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    app.dependency_overrides[deps.get_session] = lambda: session

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/trace-folders/{FOLDER_ID}/shares", json={"email": email}
        )

    assert response.status_code == 204
    lookup = _sql(session.scalars.await_args.args[0])
    assert f"lower(users.email) = '{email.strip().lower()}'" in lookup
    assert "users.is_active IS true" in lookup
    (grant,) = [
        sql
        for sql in _writes(session)
        if sql.startswith("INSERT INTO trace_folder_shares")
    ]
    assert f"VALUES ('{FOLDER_ID}', '{SHAREE.user_id}')" in grant


@pytest.mark.parametrize(
    "accounts",
    [
        [],
        [
            SimpleNamespace(
                user_id="one", email="reader@example.com", display_name=None
            ),
            SimpleNamespace(
                user_id="two", email="reader@example.com", display_name=None
            ),
        ],
    ],
)
async def test_share_folder_by_email_refuses_unresolved_email(
    accounts: list[SimpleNamespace],
) -> None:
    """An unknown or duplicate email answers like benchmark sharing's 422."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = accounts

    with pytest.raises(HTTPException) as refused:
        await traces.share_trace_folder(
            OWNER,
            session,
            FOLDER_ID,
            traces.TraceFolderShareWrite(email="reader@example.com"),
        )

    assert refused.value.status_code == 422
    assert refused.value.detail == (
        "Use the exact email of one active GE account. The recipient must sign in "
        "first; duplicate emails need an administrator to resolve them."
    )
    assert not [
        sql
        for sql in _writes(session)
        if sql.startswith("INSERT INTO trace_folder_shares")
    ]


async def test_share_folder_by_email_refuses_the_owners_own_address() -> None:
    """Sharing by the owner's own email answers the benchmark's owner 422."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _folder()
    session.scalars.return_value = [
        SimpleNamespace(
            user_id=OWNER.user_id, email="owner@example.com", display_name="Owner"
        )
    ]

    with pytest.raises(HTTPException) as refused:
        await traces.share_trace_folder(
            OWNER,
            session,
            FOLDER_ID,
            traces.TraceFolderShareWrite(email="owner@example.com"),
        )

    assert refused.value.status_code == 422
    assert refused.value.detail == "The workflow owner already has access."
    assert not [
        sql
        for sql in _writes(session)
        if sql.startswith("INSERT INTO trace_folder_shares")
    ]


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_share_folder_by_email_refuses_operators_with_trace_conflict(
    role: Role,
) -> None:
    """An operator email still gets the trace route's owner/operator refusal."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_folder(), role]
    session.scalars.return_value = [
        SimpleNamespace(
            user_id="operator", email="operator@example.com", display_name=None
        )
    ]

    with pytest.raises(HTTPException) as refused:
        await traces.share_trace_folder(
            OWNER,
            session,
            FOLDER_ID,
            traces.TraceFolderShareWrite(email="operator@example.com"),
        )

    assert refused.value.status_code == 409
    assert refused.value.detail == (
        "workflows cannot be shared with their owner or operators"
    )


@pytest.mark.parametrize(
    "body", [{}, {"user_id": SHAREE.user_id, "email": "sharee@example.com"}]
)
def test_trace_folder_share_write_requires_one_recipient(
    body: dict[str, str],
) -> None:
    """The request names exactly one account, by user_id or exact email."""
    with pytest.raises(ValidationError) as refused:
        traces.TraceFolderShareWrite.model_validate(body)

    assert "provide exactly one of user_id or email" in str(refused.value)


@pytest.mark.parametrize("recipient_role", [Role.CONTRIBUTOR, Role.LAB, None])
async def test_share_known_reader_and_unknown_recipient_have_empty_204(
    recipient_role: Role | None,
) -> None:
    """An unknown recipient has the reader response without inserting a grant."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_folder(), recipient_role]
    app = FastAPI()
    app.include_router(traces.router)
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    app.dependency_overrides[deps.get_session] = lambda: session

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            f"/trace-folders/{FOLDER_ID}/shares", json={"user_id": SHAREE.user_id}
        )

    assert response.status_code == 204
    assert response.content == b""
    assert session.scalar.await_count == 2
    owner_lookup, recipient_lookup = (
        _sql(call.args[0]) for call in session.scalar.await_args_list
    )
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in owner_lookup
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in owner_lookup
    assert "FOR UPDATE" in owner_lookup
    assert recipient_lookup == (
        "SELECT users.role FROM users "
        f"WHERE users.user_id = '{SHAREE.user_id}' FOR SHARE"
    )
    if recipient_role is None:
        session.execute.assert_not_awaited()
        session.flush.assert_not_awaited()
    else:
        (grant,) = _writes(session)
        assert f"VALUES ('{FOLDER_ID}', '{SHAREE.user_id}')" in grant
        assert "ON CONFLICT (folder_id, user_id) DO NOTHING" in grant
        session.flush.assert_awaited_once_with()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "recipient",
    [
        OWNER,
        Principal(user_id="admin", role=Role.ADMIN),
        Principal(user_id="dev", role=Role.DEV),
    ],
)
async def test_share_refuses_owner_and_operators_with_a_stable_conflict(
    recipient: Principal,
) -> None:
    """Owners and operators cannot receive a useless or prohibited reader grant."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [_folder(), recipient.role]

    with pytest.raises(HTTPException) as refused:
        await traces.share_trace_folder(
            OWNER,
            session,
            FOLDER_ID,
            traces.TraceFolderShareWrite(user_id=recipient.user_id),
        )

    assert refused.value.status_code == 409
    assert refused.value.detail == (
        "workflows cannot be shared with their owner or operators"
    )
    lookup = _sql(session.scalar.await_args_list[0].args[0])
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in lookup
    session.execute.assert_not_awaited()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("user_id", [OWNER.user_id, SHAREE.user_id, "unknown"])
async def test_share_checks_folder_ownership_before_the_recipient(user_id: str) -> None:
    """A missing owned folder never queries or distinguishes a recipient."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None

    with pytest.raises(HTTPException) as refused:
        await traces.share_trace_folder(
            OWNER, session, FOLDER_ID, traces.TraceFolderShareWrite(user_id=user_id)
        )

    assert refused.value.status_code == 404
    session.scalar.assert_awaited_once()
    lookup = _sql(session.scalar.await_args.args[0])
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in lookup
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in lookup
    session.execute.assert_not_awaited()
    session.flush.assert_not_awaited()


@pytest.mark.parametrize("role", list(Role))
async def test_stranger_cannot_open_lane_storage(role: Role) -> None:
    """A lane UUID alone grants no access to the content store."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    storage = AsyncMock(spec=ObjectStorage)
    stranger = Principal(user_id="stranger", role=role)

    with pytest.raises(trace_service.TraceNotFound):
        await trace_service.read_trace_lane_display(session, stranger, storage, LEAD_ID)

    _assert_folder_visibility(session.scalar.await_args.args[0], stranger)
    storage.stat.assert_not_awaited()
    storage.get_prefix.assert_not_awaited()


@pytest.mark.parametrize("role", list(Role))
async def test_display_downloads_and_masks_only_the_verified_atif(role: Role) -> None:
    """Playback checks the ATIF hash and masks credential shapes before chunking."""
    secret = "sk-proj-" + "A7b8C9d0E1f2G3h4" * 4
    content = json.dumps({"steps": [{"message": f"ready {secret}"}]}).encode()
    digest = digest_bytes(content)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _lane(atif_digest=digest)
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(content)
    storage.get_prefix.return_value = content

    principal = Principal(user_id=OWNER.user_id, role=role)
    display = await traces.get_trace_lane_display(principal, session, storage, LEAD_ID)
    _assert_folder_visibility(session.scalar.await_args.args[0], principal)

    storage.stat.assert_awaited_once_with(digest)
    storage.get_prefix.assert_awaited_once_with(digest, len(content) + 1)
    assert display.metadata["step_count"] == 1
    (chunk,) = display.chunks
    assert json.loads(chunk.content)["message"].startswith("ready [redacted:")
    assert secret not in chunk.content


async def test_display_refuses_a_corrupt_atif() -> None:
    """An object at the requested address must still match its stored hash."""
    content = b'{"steps":[]}'
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _lane()
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = len(content)
    storage.get_prefix.return_value = content

    with pytest.raises(trace_service.TraceNotFound):
        await trace_service.read_trace_lane_display(session, OWNER, storage, LEAD_ID)


async def test_display_refuses_oversized_atif_before_transfer() -> None:
    """The existing playback limit bounds the read before any blob transfer."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _lane()
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = MAX_PLAYBACK_BYTES + 1

    with pytest.raises(trace_service.TraceDisplayTooLarge):
        await trace_service.read_trace_lane_display(session, OWNER, storage, LEAD_ID)

    storage.get_prefix.assert_not_awaited()


async def test_display_maps_oversized_atif_to_413() -> None:
    """The display endpoint exposes the playback limit as an HTTP 413."""
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = _lane()
    storage = AsyncMock(spec=ObjectStorage)
    storage.stat.return_value = MAX_PLAYBACK_BYTES + 1

    with pytest.raises(HTTPException) as refused:
        await traces.get_trace_lane_display(OWNER, session, storage, LEAD_ID)

    assert refused.value.status_code == 413
    storage.get_prefix.assert_not_awaited()


def test_folder_name_is_unique_per_owner_under_the_conflict_constraint() -> None:
    """The DDL preserves per-owner names and the constraint translated to 409."""
    ddl = _sql(CreateTable(cast(sa.Table, TraceFolder.__table__)))
    assert "CONSTRAINT uq_trace_folders_owner_id_name UNIQUE (owner_id, name)" in ddl


@pytest.mark.parametrize(
    ("field", "stored", "expected"),
    [
        ("source", "codex", TraceSource.CODEX),
        ("status", "ready", TraceGroupStatus.READY),
    ],
)
def test_trace_group_enum_attributes_keep_text_storage(
    field: str, stored: str, expected: TraceSource | TraceGroupStatus
) -> None:
    """Load typed enum attributes from the existing PostgreSQL TEXT columns."""
    column_type = TraceGroup.__table__.c[field].type
    dialect = postgresql.dialect()
    assert column_type.compile(dialect=dialect) == "TEXT"
    processor = column_type.result_processor(dialect, None)
    assert processor is not None
    assert processor(stored) is expected


def test_lane_parent_foreign_key_rejects_other_groups() -> None:
    """A parent lane must exist under the very same trace group."""
    ddl = _sql(CreateTable(cast(sa.Table, TraceLane.__table__)))
    assert (
        "FOREIGN KEY(group_id, parent_lane_id) "
        "REFERENCES trace_lanes (group_id, lane_id)" in ddl
    )


def test_only_one_parentless_lane_is_allowed_per_group() -> None:
    """The actual model index is unique only for lanes without a parent."""
    index = next(
        index
        for index in TraceLane.__table__.indexes
        if index.name == "uq_trace_lanes_group_lead"
    )

    ddl = _sql(CreateIndex(index))
    assert index.unique is True
    assert (
        ddl == "CREATE UNIQUE INDEX uq_trace_lanes_group_lead "
        "ON trace_lanes (group_id) WHERE parent_lane_id IS NULL"
    )


def test_atif_v2_manifest_is_optional_text() -> None:
    """A lane can omit the v2 manifest and store a null digest."""
    assert "atif_v2_manifest_digest" in TraceLane.__table__.c
    column = TraceLane.__table__.c.atif_v2_manifest_digest
    assert column.type.compile(dialect=postgresql.dialect()) == "TEXT"
    assert column.nullable
    assert column.default is None
    assert column.server_default is None


def test_trace_digests_are_live_content_store_roots() -> None:
    """The sweep discovers the upload manifest and the native, v1 and v2 lane roots."""
    trace_roots = {
        (column.table.name, column.name)
        for column in digest_check_columns()
        if column.table.name in {"trace_groups", "trace_lanes"}
    }
    assert trace_roots == {
        ("trace_groups", "upload_manifest_digest"),
        ("trace_lanes", "native_digest"),
        ("trace_lanes", "atif_digest"),
        ("trace_lanes", "atif_v2_manifest_digest"),
    }


OUTSIDER = Principal(user_id="outsider", role=Role.CONTRIBUTOR)


@pytest.mark.parametrize(
    ("principal", "granted"), [(OWNER, True), (SHAREE, True), (OUTSIDER, False)]
)
async def test_folder_notices_reach_only_its_readers(
    principal: Principal, granted: bool
) -> None:
    """The folder subject passes the routes' read rule; a list subject is self-only."""
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [FOLDER_ID] if granted else []
    others = {OWNER.user_id, SHAREE.user_id, OUTSIDER.user_id} - {principal.user_id}
    asked = [
        f"trace_folder:{FOLDER_ID}",
        f"trace_folders:{principal.user_id}",
        *(f"trace_folders:{user_id}" for user_id in sorted(others)),
    ]

    heard = await readable_subjects(session, principal, asked)

    expected = {f"trace_folders:{principal.user_id}"}
    if granted:
        expected.add(f"trace_folder:{FOLDER_ID}")
    assert heard == expected
    lookup = session.scalars.await_args.args[0]
    _assert_folder_visibility(lookup, principal)
    assert f"trace_folders.folder_id IN ('{FOLDER_ID}')" in _sql(lookup)


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_operator_hears_own_folder_but_not_an_old_share(role: Role) -> None:
    """A prior grant cannot expand an operator's live subjects."""
    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [FOLDER_ID]
    principal = Principal(user_id=OWNER.user_id, role=role)
    other = UUID(int=42)
    heard = await readable_subjects(
        session, principal, [f"trace_folder:{FOLDER_ID}", f"trace_folder:{other}"]
    )

    assert heard == {f"trace_folder:{FOLDER_ID}"}
    lookup = session.scalars.await_args.args[0]
    _assert_folder_visibility(lookup, principal)
    assert str(other) in _sql(lookup)


async def _create(session: AsyncMock) -> None:
    """Create a folder whose insert assigns its id, as the flush does."""

    def assign_id() -> None:
        """Give the added folder the id its INSERT would have written."""
        session.add.call_args.args[0].folder_id = FOLDER_ID

    session.flush.side_effect = assign_id
    await trace_service.create_trace_folder(session, OWNER, "Workflow")


async def _rename(session: AsyncMock) -> None:
    """Rename the owner's folder."""
    session.scalar.return_value = _folder()
    await trace_service.rename_trace_folder(session, OWNER, FOLDER_ID, "Renamed")


async def _delete_folder(session: AsyncMock) -> None:
    """Delete the owner's folder."""
    session.scalar.return_value = _folder()
    session.scalars.return_value = []
    await trace_service.delete_trace_folder(session, OWNER, FOLDER_ID)


async def _delete_group(session: AsyncMock) -> None:
    """Delete one group from the owner's folder."""
    session.scalar.side_effect = [FOLDER_ID, _folder(), _group()]
    session.scalars.return_value = [_lane()]
    await trace_service.delete_trace_group(session, OWNER, GROUP_ID)


async def _share(session: AsyncMock) -> None:
    """Grant the sharee read access."""
    session.scalar.return_value = _folder()
    await trace_service.share_trace_folder(session, OWNER, FOLDER_ID, SHAREE.user_id)


async def _unshare(session: AsyncMock) -> None:
    """Withdraw the sharee's read access."""
    session.scalar.return_value = _folder()
    await trace_service.unshare_trace_folder(session, OWNER, FOLDER_ID, SHAREE.user_id)


@pytest.mark.parametrize(
    ("write", "changed", "notice_first"),
    [
        (_create, None, None),
        (_rename, None, None),
        (_delete_folder, "DELETE FROM trace_folder_shares ", True),
        (_delete_group, "DELETE FROM trace_groups ", True),
        (_share, "INSERT INTO trace_folder_shares ", False),
        (_unshare, "DELETE FROM trace_folder_shares ", True),
    ],
)
async def test_each_owner_write_notifies_the_folder_and_every_reader(
    write: Callable[[AsyncMock], Awaitable[None]],
    changed: str | None,
    notice_first: bool | None,
) -> None:
    """The notice reads the readers while the changed row still names them: a removal
    notifies before its delete, a new share after its insert."""
    session = AsyncMock(spec=AsyncSession)

    await write(session)

    executed = _executed(session)
    (notice,) = [sql for sql in executed if f"'trace_folder:{FOLDER_ID}'" in sql]
    readers = (
        "SELECT trace_folders.owner_id AS user_id FROM trace_folders "
        f"WHERE trace_folders.folder_id = '{FOLDER_ID}' "
        "AND trace_folders.owner_id IS NOT NULL UNION "
        "SELECT trace_folder_shares.user_id AS user_id FROM trace_folder_shares "
        f"WHERE trace_folder_shares.folder_id = '{FOLDER_ID}'"
    )
    viewers = r"'trace_folders:' \|\| (\w+)\.user_id AS subject FROM \({}\) AS \1\)"
    assert re.search(viewers.format(re.escape(readers)), notice)
    if changed is not None:
        (row_change,) = [sql for sql in executed if sql.startswith(changed)]
        before = executed.index(notice) < executed.index(row_change)
        assert before is notice_first
    session.commit.assert_not_awaited()


async def test_deleting_a_workflow_lane_cleans_rows_queues_runs_and_dates_removal() -> (
    None
):
    """Owner lane delete locks folder/runs, queues GCS prefixes, notifies details."""
    session = AsyncMock(spec=AsyncSession)
    session.sync_session = SimpleNamespace(info={})
    session.scalar.return_value = _folder()
    run_1 = TraceRun(
        run_id=UUID(int=21),
        workflow_id=FOLDER_ID,
        lane="mac",
        name="Run 1",
        folder="f-1",
        started_at=NOW,
        last_event_at=NOW,
    )
    run_2 = TraceRun(
        run_id=UUID(int=22),
        workflow_id=FOLDER_ID,
        lane="mac",
        name="Run 2",
        folder="f-2",
        started_at=NOW,
        last_event_at=NOW,
    )
    sess_1 = UUID(int=31)
    session.scalars.side_effect = [
        [run_1, run_2],
        ["mac"],
        ["file:lane-db"],
        [UUID(int=41)],
        ["brief"],
        [UUID(int=51)],
        [OWNER.user_id],
    ]
    session.execute.side_effect = lambda stmt: (
        [(run_1.run_id, sess_1)] if "FROM trace_sessions" in _sql(stmt) else None
    )

    await trace_service.delete_workflow_lane(
        session,
        OWNER,
        FOLDER_ID,
        "mac",
        refinement_configured=True,
        service_has_lane=True,
        affected_rounds=("r-mac-1", "r-master-1"),
    )

    folder_lock = _sql(session.scalar.await_args.args[0])
    assert f"trace_folders.folder_id = '{FOLDER_ID}'" in folder_lock
    assert f"trace_folders.owner_id = '{OWNER.user_id}'" in folder_lock
    assert "FOR NO KEY UPDATE" in folder_lock
    runs_lock = _sql(session.scalars.await_args_list[0].args[0])
    assert "ORDER BY trace_runs.run_id FOR UPDATE" in runs_lock
    assert "trace_runs.lane = 'mac'" in runs_lock
    repo_delete = _sql(session.scalars.await_args_list[1].args[0])
    assert repo_delete == (
        "DELETE FROM workflow_lane_repositories "
        f"WHERE workflow_lane_repositories.workflow_id = '{FOLDER_ID}' "
        "AND workflow_lane_repositories.lane = 'mac' "
        "RETURNING workflow_lane_repositories.lane"
    )
    db_delete = _sql(session.scalars.await_args_list[2].args[0])
    assert db_delete == (
        "DELETE FROM workflow_databases "
        f"WHERE workflow_databases.workflow_id = '{FOLDER_ID}' "
        "AND workflow_databases.lane = 'mac' RETURNING workflow_databases.secret_ref"
    )
    cred_delete = _sql(session.scalars.await_args_list[3].args[0])
    assert cred_delete == (
        "DELETE FROM refinement_credential_choices "
        f"WHERE refinement_credential_choices.workflow_id = '{FOLDER_ID}' "
        "AND refinement_credential_choices.lane = 'mac' "
        "AND refinement_credential_choices.eval_id IS NULL "
        "RETURNING refinement_credential_choices.choice_id"
    )
    staged_delete = _sql(session.scalars.await_args_list[4].args[0])
    assert staged_delete == (
        "DELETE FROM workflow_staged_settings "
        f"WHERE workflow_staged_settings.workflow_id = '{FOLDER_ID}' "
        "AND workflow_staged_settings.lane = 'mac' "
        "RETURNING workflow_staged_settings.name"
    )
    round_update = _sql(session.scalars.await_args_list[5].args[0])
    assert round_update == (
        "UPDATE refinement_rounds SET workflow_id=NULL "
        f"WHERE refinement_rounds.workflow_id = '{FOLDER_ID}' "
        "AND refinement_rounds.lane = 'mac' RETURNING refinement_rounds.round_id"
    )
    assert session.sync_session.info == {DISCARD_KEY: ["file:lane-db"]}
    (queued,) = session.add_all.call_args.args
    assert [(w.kind, json.loads(w.subject)) for w in queued] == [
        ("workflow", [OWNER.user_id, str(FOLDER_ID), "mac", "f-1"]),
        ("workflow", [OWNER.user_id, str(FOLDER_ID), "mac", "f-2"]),
    ]
    assert all(isinstance(w, GatewayCallWork) for w in queued)
    executed = _executed(session)
    assert any(
        sql.startswith("DELETE FROM trace_runs ") and str(UUID(int=21)) in sql
        for sql in executed
    )
    assert any("INSERT INTO data_removals " in sql for sql in executed)
    assert any("queue:data-removals" in sql for sql in executed)
    assert any(f"refinement_evals:{OWNER.user_id}" in sql for sql in executed)
    assert any(f"refinement:{FOLDER_ID}:r-mac-1" in sql for sql in executed)
    assert any(f"refinement:{FOLDER_ID}:r-master-1" in sql for sql in executed)
    assert any(f"trace_run:{run_1.run_id}" in sql for sql in executed)
    assert any(f"trace_session:{sess_1}" in sql for sql in executed)
    assert any(f"trace_run:{run_2.run_id}" in sql for sql in executed)
    assert any(f"trace_folder:{FOLDER_ID}" in sql for sql in executed)


async def test_a_lane_known_only_by_its_staged_settings_is_removed_at_the_service() -> (
    None
):
    """They may just have been handed over, so the service is asked to forget it even
    when it could not say whether it has it."""
    session = AsyncMock(spec=AsyncSession)
    session.sync_session = SimpleNamespace(info={})
    session.scalar.return_value = _folder()
    session.scalars.side_effect = [[], [], [], [], ["brief"], [], [OWNER.user_id]]
    await trace_service.delete_workflow_lane(
        session,
        OWNER,
        FOLDER_ID,
        "mac",
        refinement_configured=True,
        service_has_lane=None,
    )
    assert any("INSERT INTO data_removals " in sql for sql in _executed(session))


async def test_deleting_lane_refinement_off_or_nonexistent_skips_service_work() -> None:
    """Refinement off and nonexistent lanes enqueue no data_removals or notice."""
    for configured, service_has_lane in ((False, False), (True, False)):
        session = AsyncMock(spec=AsyncSession)
        session.sync_session = SimpleNamespace(info={})
        session.scalar.return_value = _folder()
        session.scalars.side_effect = [[], [], [], [], [], []]

        await trace_service.delete_workflow_lane(
            session,
            OWNER,
            FOLDER_ID,
            "ghost",
            refinement_configured=configured,
            service_has_lane=service_has_lane,
        )

        session.add_all.assert_not_called()
        executed = _executed(session)
        assert not any("DELETE FROM trace_runs " in sql for sql in executed)
        assert not any("INSERT INTO data_removals " in sql for sql in executed)
        assert not any(f"refinement:{FOLDER_ID}" in sql for sql in executed)
        assert any(f"trace_folder:{FOLDER_ID}" in sql for sql in executed)


async def test_delete_workflow_lane_route_auth_service_check_and_validation() -> None:
    """Owner gets 204, non-owner 404, bad lane 422, unverified 0-run outage 503."""
    app = FastAPI()
    app.include_router(workflows.router)
    app.state.api_settings = ApiSettings(
        _env_file=None, refinement_service_url="https://refinement.example.com"
    )
    service_reply: Any = {
        "lanes": [{"workflow": str(FOLDER_ID), "name": "mac"}],
        "rounds": [{"id": "r-mac-1", "workflow": str(FOLDER_ID), "lane": "mac"}],
    }

    async def fake_read(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        """Return a mock service workflow document or raise 503."""
        if isinstance(service_reply, Exception):
            raise service_reply
        return service_reply

    app.state.refinement_service = SimpleNamespace(read=fake_read)
    session = AsyncMock(spec=AsyncSession)
    session.sync_session = SimpleNamespace(info={})
    current = OWNER
    app.dependency_overrides[deps.get_current_user] = lambda: current
    app.dependency_overrides[deps.get_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for bad in ("", "a/b", ".."):
            invalid = await client.delete(
                f"/workflows/{FOLDER_ID}/lanes", params={"lane": bad}
            )
            assert invalid.status_code == 422

        session.scalar.return_value = None
        current = SHAREE
        assert (
            await client.delete(f"/workflows/{FOLDER_ID}/lanes", params={"lane": "mac"})
        ).status_code == 404

        current = OWNER
        # Nonexistent lane (neither app rows nor service): 204 and no data_removals row.
        session.reset_mock()
        session.scalar.side_effect = [FOLDER_ID, _folder()]
        session.scalars.side_effect = [[], [], [], [], [], []]
        ghost = await client.delete(
            f"/workflows/{FOLDER_ID}/lanes", params={"lane": "never-existed"}
        )
        assert ghost.status_code == 204
        assert not any(
            "INSERT INTO data_removals " in sql for sql in _executed(session)
        )

        # Service-only 0-run lane: enqueues data_removals and notifies hosted round.
        session.reset_mock()
        session.scalar.side_effect = [FOLDER_ID, _folder()]
        session.scalars.side_effect = [[], [], [], [], [], [], [OWNER.user_id]]
        ok = await client.delete(
            f"/workflows/{FOLDER_ID}/lanes", params={"lane": "mac"}
        )
        assert ok.status_code == 204
        assert any("INSERT INTO data_removals " in sql for sql in _executed(session))
        assert any(
            f"refinement:{FOLDER_ID}:r-mac-1" in sql for sql in _executed(session)
        )

        # Service outage on 0-run lane returns 503 instead of enqueueing blindly.
        service_reply = HTTPException(status_code=503, detail="unavailable")
        session.reset_mock()
        session.scalar.side_effect = [FOLDER_ID, _folder()]
        session.scalars.side_effect = [[], [], [], [], [], []]
        outage = await client.delete(
            f"/workflows/{FOLDER_ID}/lanes", params={"lane": "mac"}
        )
        assert outage.status_code == 503
        assert not any(
            "INSERT INTO data_removals " in sql for sql in _executed(session)
        )
