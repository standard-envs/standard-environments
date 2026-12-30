"""Who may link a repository to a workflow, what the link holds, and who sees it."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from repo_sources_api_support import (
    INSTALLATION,
    OLLAMA,
    PERMISSION,
    TREE,
    TREE_ROUTE,
    github_app,
    recorded,
)
from selected_reads_support import passes, selected_rows

from ge_api import deps
from ge_api.db.tables import (
    DataRemoval,
    RefinementRound,
    RepoSource,
    TraceFolder,
    TraceFolderShare,
    WorkflowLaneRepository,
    WorkflowRepository,
)
from ge_api.routers import repo_sources as repo_routes
from ge_api.routers import traces, workflows
from ge_api.services import (
    refinement_jobs,
    repo_sources,
    workflow_repositories,
)
from ge_api.services.data_removals import LANE_DELETING
from ge_api.services.refinement_roles import RefinementRefused
from ge_api.services.repo_sources import RepoSourceNotFound
from ge_api.services.traces import TraceNotFound
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Principal, Role

NOW = datetime(2026, 12, 22, tzinfo=UTC)
WORKFLOW, ADMINS_WORKFLOW, SOURCE, NEW_SOURCE = (UUID(int=n) for n in range(1, 5))
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SHAREE = Principal(user_id="sharee", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
SERVICE_URL = "https://refinement.example.com"


def _workflow(workflow_id: UUID, owner: Principal) -> TraceFolder:
    """One stored workflow."""
    return TraceFolder(
        folder_id=workflow_id,
        owner_id=owner.user_id,
        name="Nightly",
        created_at=NOW,
    )


def _source(source_id: UUID, owner: Principal, full_name: str) -> RepoSource:
    """One connected repository."""
    return RepoSource(
        source_id=source_id,
        owner_id=owner.user_id,
        installation_id=11,
        github_repo_id=source_id.int,
        full_name=full_name,
        default_branch="main",
        github_user_id=33,
        manifest_path="se.toml",
        created_at=NOW,
    )


class Store:
    """Stored rows every statement is really run over, and what happened in order."""

    def __init__(self, *rows: Any) -> None:
        """Hold *rows* as the database's."""
        self.rows = list(rows)
        self.log: list[Any] = []

    @property
    def links(self) -> list[tuple[UUID, UUID, str]]:
        """Each stored link's workflow, repository and folder."""
        return [
            (row.workflow_id, row.source_id, row.folder)
            for row in self.rows
            if isinstance(row, WorkflowRepository)
        ]

    @property
    def lane_links(self) -> list[tuple[UUID, str, UUID, str]]:
        """Each stored lane link's workflow, lane, repository and folder."""
        return [
            (row.workflow_id, row.lane, row.source_id, row.folder)
            for row in self.rows
            if isinstance(row, WorkflowLaneRepository)
        ]

    async def scalar(self, statement: Any) -> Any:
        """The first value read, or what the upsert or the delete returns."""
        if isinstance(statement, sa.sql.dml.Insert):
            stmt = cast(Any, statement)
            entity = stmt.entity_description["entity"]
            values = {column.key: value.value for column, value in stmt._values.items()}
            keys = tuple(stmt._post_values_clause.inferred_target_elements)
            self.rows = [
                row
                for row in self.rows
                if not isinstance(row, entity)
                or any(getattr(row, key) != values[key] for key in keys)
            ]
            self.rows.append(entity(linked_at=NOW, **values))
            self.log.append("write")
            return NOW
        if isinstance(statement, sa.sql.dml.Delete):
            stmt = cast(Any, statement)
            entity = stmt.entity_description["entity"]
            removed = [
                row
                for row in self.rows
                if isinstance(row, entity) and passes(row, stmt)
            ]
            self.rows = [row for row in self.rows if row not in removed]
            self.log.append("write")
            (column,) = stmt._returning
            return getattr(removed[0], column.key) if removed else None
        found = selected_rows(statement, self.rows, now=NOW)
        return found[0][0] if found else None

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each row read."""
        return [row[0] for row in selected_rows(statement, self.rows, now=NOW)]

    async def execute(self, statement: Any) -> Any:
        """The rows read."""
        found = selected_rows(statement, self.rows, now=NOW)
        return SimpleNamespace(
            one_or_none=lambda: found[0] if found else None,
            all=lambda: found,
        )

    async def get(self, entity: type[Any], key: Any) -> Any:
        """The stored row for *entity* with primary key *key*, or None."""
        (pk,) = sa.inspect(entity).primary_key
        return next(
            (
                row
                for row in self.rows
                if isinstance(row, entity) and getattr(row, pk.key) == key
            ),
            None,
        )

    async def delete(self, row: Any) -> None:
        """Remove one loaded row and mirror RepoSource cascade/set-null FKs."""
        self.rows.remove(row)
        if isinstance(row, RepoSource):
            self.rows = [
                item
                for item in self.rows
                if not (
                    isinstance(item, (WorkflowRepository, WorkflowLaneRepository))
                    and item.source_id == row.source_id
                )
            ]
            for item in self.rows:
                if (
                    isinstance(item, RefinementRound)
                    and item.source_id == row.source_id
                ):
                    item.source_id = None
        self.log.append("write")

    async def commit(self) -> None:
        """Record the commit."""
        self.log.append("commit")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    """A shared workflow, an admin's workflow, and two repositories of the owner's."""
    stored = Store(
        _workflow(WORKFLOW, OWNER),
        _workflow(ADMINS_WORKFLOW, ADMIN),
        TraceFolderShare(folder_id=WORKFLOW, user_id=SHAREE.user_id),
        _source(SOURCE, OWNER, "acme/evals"),
        _source(NEW_SOURCE, OWNER, "acme/tools"),
    )

    async def notify(_session: Any, workflow_id: UUID) -> None:
        """Record a notice where it falls among the writes."""
        stored.log.append(("notice", workflow_id))

    monkeypatch.setattr(workflow_repositories, "notify_trace_folder", notify)
    monkeypatch.setattr(repo_sources, "notify_trace_folder", notify)
    return stored


Call = Callable[..., Any]


@pytest.fixture
def call(store: Store) -> Call:
    """Send one request as a caller, to an app with or without the service's address."""

    async def send(
        who: Principal,
        method: str,
        path: str,
        *,
        url: str = SERVICE_URL,
        github: dict[str, Any] | None = None,
        **body: Any,
    ) -> httpx.Response:
        """The app's answer over the stored rows, *github* overriding GitHub's own."""
        app = FastAPI()
        app.include_router(repo_routes.router)
        app.include_router(traces.router)
        app.include_router(workflows.router)
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: store
        app.dependency_overrides[deps.get_github_app] = lambda: github_app(github)
        app.dependency_overrides[deps.get_api_config] = lambda: (
            ApiSettings.model_construct(refinement_service_url=url)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, path, json=body or None)

    return send


def _path(workflow_id: UUID = WORKFLOW) -> str:
    """The link's route on one workflow."""
    return f"/workflows/{workflow_id}/repository"


async def test_an_admin_cannot_link_someone_elses_repository(store, call):
    """An admin may read any repository, but a link would later read GitHub with the
    other person's access, so theirs is not found and nothing is written."""
    answer = await call(
        ADMIN, "PUT", _path(ADMINS_WORKFLOW), source_id=str(SOURCE), folder=""
    )
    assert (answer.status_code, store.links, store.log) == (404, [], [])


async def test_the_owner_sets_replaces_and_removes_the_link(store, call):
    """A second link takes the first one's place; each change is announced in the
    transaction that makes it, and removing nothing wakes no page."""
    first = await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder="evals/web")
    assert first.status_code == 200
    assert store.links == [(WORKFLOW, SOURCE, "evals/web")]
    second = await call(OWNER, "PUT", _path(), source_id=str(NEW_SOURCE), folder="")
    assert second.json() == {
        "source_id": str(NEW_SOURCE),
        "full_name": "acme/tools",
        "folder": "",
        "linked_at": "2026-12-22T00:00:00Z",
    }
    assert store.links == [(WORKFLOW, NEW_SOURCE, "")]
    for _ in ("linked", "already unlinked"):
        assert (await call(OWNER, "DELETE", _path())).status_code == 204
        assert store.links == []
    changed = ["write", ("notice", WORKFLOW), "commit"]
    assert store.log == [*changed * 3, "write", "commit"]


@pytest.mark.parametrize("who", [SHAREE, ADMIN], ids=["sharee", "admin"])
@pytest.mark.parametrize("scope", ["", "?lane=nightly"], ids=["workflow", "lane"])
async def test_only_the_owner_changes_a_repository_link(store, call, who, scope):
    """Reading a shared workflow or being an admin gives no say over its links."""
    path = _path() + scope
    assert (
        await call(OWNER, "PUT", path, source_id=str(SOURCE), folder="evals")
    ).is_success
    store.rows.append(_source(UUID(int=9), who, "theirs/repo"))
    before = (store.links, store.lane_links, list(store.log))

    put = await call(who, "PUT", path, source_id=str(UUID(int=9)), folder="")
    delete = await call(who, "DELETE", path)

    assert (put.status_code, delete.status_code) == (404, 404)
    assert (store.links, store.lane_links, store.log) == before


async def test_a_reader_sees_the_link_but_not_the_owners_connection(store, call):
    """People it is shared with see the repository's name and folder, never the id that
    names the owner's connection; a workflow with no link says so."""
    path = f"/trace-folders/{WORKFLOW}"
    assert (await call(SHAREE, "GET", path)).json()["refinement"] == {
        "repository": None,
        "lane_repositories": {},
    }
    await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder="evals")
    seen = {
        who.user_id: (await call(who, "GET", path)).json()["refinement"]["repository"]
        for who in (OWNER, SHAREE)
    }
    shown = {
        "full_name": "acme/evals",
        "folder": "evals",
        "linked_at": "2026-12-22T00:00:00Z",
    }
    assert seen == {
        "owner": shown | {"source_id": str(SOURCE)},
        "sharee": shown | {"source_id": None},
    }


async def test_lane_links_have_separate_rows_and_follow_workflow_visibility(
    store, call
):
    """Each lane has its own link and readers lose it when the workflow share ends."""
    path = _path()
    detail = f"/trace-folders/{WORKFLOW}"
    for scope, source, folder in (
        ("?lane=", SOURCE, ""),
        ("?lane=nightly", NEW_SOURCE, "skills"),
        ("?lane=weekly", SOURCE, "evals"),
        ("?lane=nightly", NEW_SOURCE, "docs"),
    ):
        saved = await call(
            OWNER, "PUT", path + scope, source_id=str(source), folder=folder
        )
        assert saved.status_code == 200

    owner = (await call(OWNER, "GET", detail)).json()["refinement"]
    viewer = (await call(SHAREE, "GET", detail)).json()["refinement"]
    assert owner["repository"]["source_id"] == str(SOURCE)
    assert {
        lane: (row["source_id"], row["full_name"], row["folder"])
        for lane, row in owner["lane_repositories"].items()
    } == {
        "nightly": (str(NEW_SOURCE), "acme/tools", "docs"),
        "weekly": (str(SOURCE), "acme/evals", "evals"),
    }
    assert viewer["lane_repositories"] == {
        lane: row | {"source_id": None}
        for lane, row in owner["lane_repositories"].items()
    }

    assert (await call(OWNER, "DELETE", path + "?lane=nightly")).status_code == 204
    assert store.links == [(WORKFLOW, SOURCE, "")]
    assert store.lane_links == [(WORKFLOW, "weekly", SOURCE, "evals")]
    viewer = (await call(SHAREE, "GET", detail)).json()["refinement"]
    assert list(viewer["lane_repositories"]) == ["weekly"]
    store.rows = [row for row in store.rows if not isinstance(row, TraceFolderShare)]
    assert (await call(SHAREE, "GET", detail)).status_code == 404


@pytest.mark.parametrize("lane", ["%20%20", "a%2Fb"])
async def test_a_malformed_lane_does_not_write_the_workflow_link(store, call, lane):
    """Invalid lane queries cannot fall through to a workflow write or clear."""
    path = f"{_path()}?lane={lane}"
    assert (
        await call(OWNER, "PUT", path, source_id=str(SOURCE), folder="")
    ).status_code == 422
    assert (await call(OWNER, "DELETE", path)).status_code == 422
    assert (store.links, store.lane_links, store.log) == ([], [], [])


async def test_the_links_are_kept_and_shown_before_refinement_is_on(store, call):
    """`refinement` still says there is no service, which pages read as off; the links
    are the app's own, by the same rules for who sees what."""
    path = f"/trace-folders/{WORKFLOW}"
    for scope, folder in (("", "evals"), ("?lane=nightly", "skills")):
        saved = await call(
            OWNER, "PUT", _path() + scope, url="", source_id=str(SOURCE), folder=folder
        )
        assert saved.status_code == 200
    seen = {}
    for who in (OWNER, SHAREE):
        off = (await call(who, "GET", path, url="")).json()
        on = (await call(who, "GET", path)).json()
        assert off["refinement"] is None
        assert off["repository_links"] == on["repository_links"] == on["refinement"]
        links = off["repository_links"]
        lane = links["lane_repositories"]["nightly"]
        seen[who.user_id] = [
            (one["folder"], one["source_id"]) for one in (links["repository"], lane)
        ]
    assert seen == {
        "owner": [("evals", str(SOURCE)), ("skills", str(SOURCE))],
        "sharee": [("evals", None), ("skills", None)],
    }
    assert (await call(SHAREE, "DELETE", _path(), url="")).status_code == 404
    assert (await call(OWNER, "DELETE", _path(), url="")).status_code == 204
    assert (store.links, len(store.lane_links)) == ([], 1)


def _table_takes(folder: str, model: type[Any] = WorkflowRepository) -> bool:
    """Whether *model*'s `folder_inside_repository` CHECK lets *folder* in."""
    table = cast(sa.Table, model.__table__)
    (check,) = (
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
        and isinstance(constraint.name, str)
        and constraint.name.endswith("folder_inside_repository")
    )
    refused = re.fullmatch(r"folder = '' OR folder !~ '(.+)'", str(check.sqltext))
    assert refused is not None
    return not folder or not re.search(refused[1].replace("$", r"\Z"), folder)


@pytest.mark.parametrize(
    "folder",
    [
        "",
        "evals",
        "evals/web app",
        "it's",
        'say "hi"',
        "日本/テスト",
        "...",
        "a/.b/c..d",
    ],
)
async def test_a_folder_git_can_hold_is_linked_as_written(store, call, folder):
    """Quotes, spaces, other scripts and dotted names are ordinary folder names."""
    answer = await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder=folder)
    assert answer.status_code == 200
    assert store.links == [(WORKFLOW, SOURCE, folder)]
    assert _table_takes(folder, WorkflowRepository)
    assert _table_takes(folder, WorkflowLaneRepository)


@pytest.mark.parametrize(
    "folder",
    ["/", "/evals", "evals/", "a//b", ".", "..", "a/../b", "../b", "a/.", "a\x00b"],
)
async def test_a_path_that_leaves_the_repository_is_refused(store, call, folder):
    """Nothing is stored that names a place outside the repository, or no folder. The
    table refuses the same, but for a NUL, which no Postgres text can hold."""
    answer = await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder=folder)
    assert (answer.status_code, store.links, store.log) == (422, [], [])
    assert "\x00" in folder or not _table_takes(folder, WorkflowRepository)
    assert "\x00" in folder or not _table_takes(folder, WorkflowLaneRepository)


async def test_removing_a_repository_tells_each_linked_workflow_first(store, call):
    """The link goes with the repository, so its notice must read the workflow's
    readers and be queued before the delete; other workflows hear nothing."""
    others = [_workflow(UUID(int=n), OWNER) for n in (20, 21)]
    store.rows += others
    for workflow_id, source_id in (
        (WORKFLOW, SOURCE),
        (others[0].folder_id, SOURCE),
        (others[1].folder_id, NEW_SOURCE),
    ):
        store.rows.append(
            WorkflowRepository(
                workflow_id=workflow_id, source_id=source_id, folder="", linked_at=NOW
            )
        )
    answer = await call(OWNER, "DELETE", f"/repo-sources/{SOURCE}")
    assert answer.status_code == 204
    assert store.log == [
        ("notice", WORKFLOW),
        ("notice", others[0].folder_id),
        "write",
        "commit",
    ]


@pytest.fixture
def recorded_source(store: Store) -> str:
    """The tree route of the owner's connection to the repository GitHub's recorded
    answers are about."""
    source = _source(UUID(int=30), OWNER, recorded("repository")["full_name"])
    source.installation_id, source.github_repo_id = INSTALLATION, OLLAMA
    source.github_user_id = recorded("user")["id"]
    store.rows.append(source)
    return f"/repo-sources/{source.source_id}/tree"


async def test_the_owner_lists_the_files_at_the_newest_commit(call, recorded_source):
    """Files only, as GitHub sizes them: a folder is where files are, so its own entry
    is left out."""
    answer = await call(OWNER, "GET", recorded_source)
    assert answer.status_code == 200
    tree = answer.json()
    assert (tree["commit"], tree["truncated"]) == (
        recorded("commit_head")["sha"],
        False,
    )
    assert "environment" not in tree["paths"]
    assert {"README.md", "environment/Dockerfile"} <= set(tree["paths"])
    assert (tree["sizes"]["README.md"], tree["sizes"]["environment/Dockerfile"]) == (
        2143,
        1357,
    )


async def test_nobody_else_lists_the_owners_files(call, recorded_source):
    """The files are read with the owner's GitHub access, so an admin sees none."""
    assert (await call(ADMIN, "GET", recorded_source)).status_code == 404


async def test_a_tree_github_cuts_short_lists_nothing(call, recorded_source):
    """Part of a tree would hide folders without saying so."""
    cut = {TREE_ROUTE: (200, TREE | {"truncated": True})}
    answer = await call(OWNER, "GET", recorded_source, github=cut)
    assert answer.status_code == 200
    assert answer.json() | {"commit": ""} == {
        "commit": "",
        "truncated": True,
        "paths": [],
        "sizes": {},
    }


@pytest.mark.parametrize(
    ("route", "status"),
    [
        (PERMISSION, 404),
        (f"POST /app/installations/{INSTALLATION}/access_tokens", 404),
        ("GET /repos/davidbzyk/Ollama/commits/main", 409),
    ],
    ids=["owner-lost-access", "app-uninstalled", "no-commit-yet"],
)
async def test_an_unreadable_repository_says_why(call, recorded_source, route, status):
    """Each is the user's to fix on GitHub, so it is told apart from a failed read."""
    answer = await call(OWNER, "GET", recorded_source, github={route: (status, {})})
    assert answer.status_code == 409
    assert answer.json()["detail"]


async def test_lane_link_overrides_then_inherits_the_workflow(store):
    """Clearing an override restores the workflow link until it too is removed."""
    workflow = _workflow(WORKFLOW, OWNER)
    await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(source_id=SOURCE, folder="root"),
    )
    mac = await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(
            source_id=NEW_SOURCE, folder="apps/mac"
        ),
        lane="mac",
    )
    assert (mac.full_name, mac.folder, mac.source_id) == (
        "acme/tools",
        "apps/mac",
        NEW_SOURCE,
    )
    replaced = await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(
            source_id=SOURCE, folder="apps/mac-v2"
        ),
        lane=" mac ",
    )
    assert (replaced.full_name, replaced.folder, replaced.source_id) == (
        "acme/evals",
        "apps/mac-v2",
        SOURCE,
    )
    await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(
            source_id=NEW_SOURCE, folder="linux"
        ),
        lane="linux",
    )
    assert list(
        (
            await workflow_repositories.read_workflow_lane_repositories(
                store, OWNER, workflow
            )
        ).keys()
    ) == ["linux", "mac"]
    inherited = await workflow_repositories.read_lane_repository(
        store, SHAREE, workflow, "staging"
    )
    assert inherited is not None
    assert (inherited.full_name, inherited.folder, inherited.source_id) == (
        "acme/evals",
        "root",
        None,
    )
    source, folder = await refinement_jobs.linked_repository(store, WORKFLOW, "staging")
    assert (source.source_id, folder) == (SOURCE, "root")
    await workflow_repositories.unlink_workflow_repository(
        store, OWNER, WORKFLOW, lane="mac"
    )
    # Clearing an already absent lane emits no second notice.
    before_second_clear = list(store.log)
    await workflow_repositories.unlink_workflow_repository(
        store, OWNER, WORKFLOW, lane="mac"
    )
    assert store.log == [*before_second_clear, "write"]
    restored = await workflow_repositories.read_lane_repository(
        store, OWNER, workflow, "mac"
    )
    assert restored is not None
    assert (restored.source_id, restored.folder) == (SOURCE, "root")
    source, folder = await refinement_jobs.linked_repository(store, WORKFLOW, "mac")
    assert (source.source_id, folder) == (SOURCE, "root")
    linux_source, linux_folder = await refinement_jobs.linked_repository(
        store, WORKFLOW, lane="linux"
    )
    assert (linux_source.source_id, linux_folder) == (NEW_SOURCE, "linux")
    default_source, default_folder = await refinement_jobs.linked_repository(
        store, WORKFLOW
    )
    assert (default_source.source_id, default_folder) == (SOURCE, "root")
    # Removing the workflow default leaves explicit lane links intact.
    await workflow_repositories.unlink_workflow_repository(store, OWNER, WORKFLOW)
    with pytest.raises(RefinementRefused) as no_default:
        await refinement_jobs.linked_repository(store, WORKFLOW)
    assert no_default.value.code == "no_repository"
    assert (
        await workflow_repositories.read_lane_repository(store, OWNER, workflow, "mac")
        is None
    )
    with pytest.raises(RefinementRefused) as missing:
        await refinement_jobs.linked_repository(store, WORKFLOW, "mac")
    assert missing.value.code == "no_repository"
    source, folder = await refinement_jobs.linked_repository(store, WORKFLOW, "linux")
    assert (source.source_id, folder) == (NEW_SOURCE, "linux")
    assert store.lane_links == [(WORKFLOW, "linux", NEW_SOURCE, "linux")]


async def test_a_reader_sees_lane_links_without_the_owners_connection(store):
    """Owner sees each lane link's source_id; sharee sees full_name and folder only."""
    workflow = _workflow(WORKFLOW, OWNER)
    await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(
            source_id=NEW_SOURCE, folder="apps/mac"
        ),
        lane="mac",
    )
    owner_one = await workflow_repositories.read_lane_repository(
        store, OWNER, workflow, "mac"
    )
    sharee_one = await workflow_repositories.read_lane_repository(
        store, SHAREE, workflow, "mac"
    )
    assert owner_one is not None and sharee_one is not None
    assert (owner_one.source_id, sharee_one.source_id) == (NEW_SOURCE, None)
    assert (owner_one.full_name, owner_one.folder) == (
        sharee_one.full_name,
        sharee_one.folder,
    )
    owner_all = await workflow_repositories.read_workflow_lane_repositories(
        store, OWNER, workflow
    )
    sharee_all = await workflow_repositories.read_workflow_lane_repositories(
        store, SHAREE, workflow
    )
    assert owner_all["mac"].source_id == NEW_SOURCE
    assert sharee_all["mac"].source_id is None


@pytest.mark.parametrize("who", [SHAREE, ADMIN], ids=["sharee", "admin"])
async def test_only_the_owner_changes_a_lanes_link(store, who):
    """Sharees and admins cannot link or unlink another owner's lane, and an admin
    cannot link another owner's repository onto their own workflow's lane."""
    store.rows.append(
        WorkflowLaneRepository(
            workflow_id=WORKFLOW,
            lane="mac",
            source_id=SOURCE,
            folder="evals",
            linked_at=NOW,
        )
    )
    other_source = _source(UUID(int=9), who, "theirs/repo")
    store.rows.append(other_source)
    body = workflow_repositories.WorkflowRepositoryWrite(
        source_id=other_source.source_id, folder=""
    )
    with pytest.raises(TraceNotFound):
        await workflow_repositories.link_workflow_repository(
            store, who, WORKFLOW, body, lane="mac"
        )
    with pytest.raises(TraceNotFound):
        await workflow_repositories.unlink_workflow_repository(
            store, who, WORKFLOW, lane="mac"
        )
    assert (store.lane_links, store.log) == ([(WORKFLOW, "mac", SOURCE, "evals")], [])
    if who is ADMIN:
        with pytest.raises(RepoSourceNotFound):
            await workflow_repositories.link_workflow_repository(
                store,
                ADMIN,
                ADMINS_WORKFLOW,
                workflow_repositories.WorkflowRepositoryWrite(
                    source_id=SOURCE, folder=""
                ),
                lane="mac",
            )
        assert store.log == []


@pytest.mark.parametrize(
    "bad_lane",
    ["   ", "\t\n", ".", "..", "a/b", "a\\b", "a\x00b", "x" * 256],
)
async def test_whitespace_and_invalid_lanes_are_refused_before_selecting_a_table(
    store, bad_lane
):
    """Supplied whitespace or invalid lane names raise ValueError before any table
    read or write, never falling back to the workflow link."""
    store.rows.append(
        WorkflowRepository(
            workflow_id=WORKFLOW, source_id=SOURCE, folder="root", linked_at=NOW
        )
    )
    body = workflow_repositories.WorkflowRepositoryWrite(
        source_id=NEW_SOURCE, folder=""
    )
    with pytest.raises(ValueError):
        await workflow_repositories.link_workflow_repository(
            store, OWNER, WORKFLOW, body, lane=bad_lane
        )
    with pytest.raises(ValueError):
        await workflow_repositories.unlink_workflow_repository(
            store, OWNER, WORKFLOW, lane=bad_lane
        )
    with pytest.raises(ValueError):
        await workflow_repositories.read_lane_repository(
            store, OWNER, _workflow(WORKFLOW, OWNER), bad_lane
        )
    with pytest.raises(ValueError):
        await refinement_jobs.linked_repository(store, WORKFLOW, lane=bad_lane)
    assert (store.links, store.lane_links, store.log) == (
        [(WORKFLOW, SOURCE, "root")],
        [],
        [],
    )


async def test_read_lane_repository_refuses_empty_lane(store):
    """Reading one lane rejects an empty lane string instead of reading workflow."""
    with pytest.raises(ValueError):
        await workflow_repositories.read_lane_repository(
            store, OWNER, _workflow(WORKFLOW, OWNER), ""
        )


async def test_removing_a_source_notifies_each_workflow_once_across_default_and_lanes(
    store,
):
    """Deleting a source notifies each linked workflow once across both tables, restores
    any remaining workflow default for new rounds, and disconnects pinned rounds."""
    both_wf = _workflow(UUID(int=20), OWNER)
    third_wf = _workflow(UUID(int=21), OWNER)
    store.rows += [both_wf, third_wf]
    store.rows += [
        # WORKFLOW keeps a different default (NEW_SOURCE) while its lanes use SOURCE.
        WorkflowRepository(
            workflow_id=WORKFLOW, source_id=SOURCE, folder="root", linked_at=NOW
        ),
        WorkflowLaneRepository(
            workflow_id=WORKFLOW,
            lane="mac",
            source_id=SOURCE,
            folder="apps/mac",
            linked_at=NOW,
        ),
        WorkflowLaneRepository(
            workflow_id=WORKFLOW,
            lane="linux",
            source_id=SOURCE,
            folder="apps/linux",
            linked_at=NOW,
        ),
        # both_wf stays linked to SOURCE in BOTH tables at deletion (cross-table dedup).
        WorkflowRepository(
            workflow_id=both_wf.folder_id,
            source_id=SOURCE,
            folder="both-root",
            linked_at=NOW,
        ),
        WorkflowLaneRepository(
            workflow_id=both_wf.folder_id,
            lane="ci",
            source_id=SOURCE,
            folder="both-ci",
            linked_at=NOW,
        ),
        WorkflowLaneRepository(
            workflow_id=third_wf.folder_id,
            lane="ci",
            source_id=NEW_SOURCE,
            folder="",
            linked_at=NOW,
        ),
    ]
    pinned = RefinementRound(
        round_id=UUID(int=90),
        workflow_id=WORKFLOW,
        user_id=OWNER.user_id,
        source_id=SOURCE,
        github_repo_id=SOURCE.int,
        full_name="acme/evals",
        folder="apps/mac",
        lane="mac",
        commit_sha="a" * 40,
        created_at=NOW,
    )
    store.rows.append(pinned)
    # Pinned round keeps its source/folder when WORKFLOW's default moves to NEW_SOURCE.
    await workflow_repositories.link_workflow_repository(
        store,
        OWNER,
        WORKFLOW,
        workflow_repositories.WorkflowRepositoryWrite(
            source_id=NEW_SOURCE, folder="other"
        ),
    )
    kept_source, kept_folder = await refinement_jobs._kept(store, pinned)
    assert (kept_source.source_id, kept_folder) == (SOURCE, "apps/mac")
    store.log.clear()
    await repo_sources.delete_repo_source(store, OWNER, SOURCE)
    assert store.log == [
        ("notice", WORKFLOW),
        ("notice", both_wf.folder_id),
        "write",
    ]
    assert store.links == [(WORKFLOW, NEW_SOURCE, "other")]
    assert store.lane_links == [(third_wf.folder_id, "ci", NEW_SOURCE, "")]
    source, folder = await refinement_jobs.linked_repository(store, WORKFLOW, "mac")
    assert (source.source_id, folder) == (NEW_SOURCE, "other")
    with pytest.raises(RefinementRefused) as both_default_gone:
        await refinement_jobs.linked_repository(store, both_wf.folder_id)
    assert both_default_gone.value.code == "no_repository"
    with pytest.raises(RefinementRefused) as both_lane_gone:
        await refinement_jobs.linked_repository(store, both_wf.folder_id, lane="ci")
    assert both_lane_gone.value.code == "no_repository"
    default_source, default_folder = await refinement_jobs.linked_repository(
        store, WORKFLOW
    )
    assert (default_source.source_id, default_folder) == (NEW_SOURCE, "other")
    # Pinned round now reports disconnected because its source_id was cleared.
    with pytest.raises(RefinementRefused) as round_disconnected:
        await refinement_jobs._kept(store, pinned)
    assert round_disconnected.value.code == "disconnected"


async def test_linking_repository_to_deleting_lane_returns_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open lane removal blocks lane repository links while workflow links stay open."""
    store = Store(
        _workflow(WORKFLOW, OWNER),
        _source(SOURCE, OWNER, "acme/evals"),
        DataRemoval(
            removal_id=UUID(int=96),
            scope="lane",
            owner_id=OWNER.user_id,
            workflow_id=WORKFLOW,
            lane="mac",
            remove_at=NOW,
            attempts=0,
            created_at=NOW,
        ),
    )

    async def notify(_session: Any, folder_id: UUID) -> None:
        """Record the trace-folder notice without evaluating pg_notify SQL."""
        store.log.append(("notice", folder_id))

    monkeypatch.setattr(workflow_repositories, "notify_trace_folder", notify)
    app = FastAPI()
    app.include_router(workflows.router)
    app.dependency_overrides[deps.get_current_user] = lambda: OWNER
    app.dependency_overrides[deps.get_session] = lambda: store
    body = {"source_id": str(SOURCE), "folder": "apps/mac"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        blocked = await client.put(
            f"/workflows/{WORKFLOW}/repository", params={"lane": "mac"}, json=body
        )
        assert (blocked.status_code, blocked.json()) == (409, {"detail": LANE_DELETING})
        wf_ok = await client.put(f"/workflows/{WORKFLOW}/repository", json=body)
        other_ok = await client.put(
            f"/workflows/{WORKFLOW}/repository", params={"lane": "linux"}, json=body
        )
        assert (wf_ok.status_code, other_ok.status_code) == (200, 200)
