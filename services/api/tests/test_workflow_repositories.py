"""Who may link a repository to a workflow, what the link holds, and who sees it."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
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
    RepoSource,
    TraceFolder,
    TraceFolderShare,
    WorkflowRepository,
)
from ge_api.routers import repo_sources as repo_routes
from ge_api.routers import traces, workflows
from ge_api.services import repo_sources, workflow_repositories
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
        keeps_refinement=False,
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

    async def scalar(self, statement: Any) -> Any:
        """The first value read, or what the upsert or the delete returns."""
        if isinstance(statement, sa.sql.dml.Insert):
            values = {
                column.key: value.value for column, value in statement._values.items()
            }
            (key,) = statement._post_values_clause.inferred_target_elements
            self.rows = [
                row
                for row in self.rows
                if not isinstance(row, WorkflowRepository)
                or getattr(row, key) != values[key]
            ]
            self.rows.append(WorkflowRepository(linked_at=NOW, **values))
            self.log.append("write")
            return NOW
        if isinstance(statement, sa.sql.dml.Delete):
            entity = statement.entity_description["entity"]
            removed = [
                row
                for row in self.rows
                if isinstance(row, entity) and passes(row, statement)
            ]
            self.rows = [row for row in self.rows if row not in removed]
            self.log.append("write")
            (column,) = statement._returning
            return getattr(removed[0], column.key) if removed else None
        found = selected_rows(statement, self.rows, now=NOW)
        return found[0][0] if found else None

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each row read."""
        return [row[0] for row in selected_rows(statement, self.rows, now=NOW)]

    async def execute(self, statement: Any) -> Any:
        """The rows read."""
        found = selected_rows(statement, self.rows, now=NOW)
        return SimpleNamespace(one_or_none=lambda: found[0] if found else None)

    async def delete(self, row: Any) -> None:
        """Remove one loaded row."""
        self.rows.remove(row)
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
async def test_only_the_owner_changes_a_workflows_link(store, call, who):
    """Reading a shared workflow, or being an admin, gives no say over its link."""
    link = WorkflowRepository(
        workflow_id=WORKFLOW, source_id=SOURCE, folder="evals", linked_at=NOW
    )
    store.rows += [link, _source(UUID(int=9), who, "theirs/repo")]
    put = await call(who, "PUT", _path(), source_id=str(UUID(int=9)), folder="")
    delete = await call(who, "DELETE", _path())
    assert (put.status_code, delete.status_code) == (404, 404)
    assert (store.links, store.log) == ([(WORKFLOW, SOURCE, "evals")], [])


async def test_a_reader_sees_the_link_but_not_the_owners_connection(store, call):
    """People it is shared with see the repository's name and folder, never the id that
    names the owner's connection; a workflow with no link says so."""
    path = f"/trace-folders/{WORKFLOW}"
    assert (await call(SHAREE, "GET", path)).json()["refinement"] == {
        "repository": None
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


async def test_without_the_services_address_there_is_no_refinement(store, call):
    """A copy with no refinement service shows none, even over a link stored earlier,
    and changes none."""
    await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder="evals")
    before = (store.links, list(store.log))
    folder = await call(OWNER, "GET", f"/trace-folders/{WORKFLOW}", url="")
    assert folder.json()["refinement"] is None
    put = await call(
        OWNER, "PUT", _path(), url="", source_id=str(NEW_SOURCE), folder=""
    )
    delete = await call(OWNER, "DELETE", _path(), url="")
    assert (put.status_code, delete.status_code) == (404, 404)
    assert (store.links, store.log) == before


def _table_takes(folder: str) -> bool:
    """Whether the table's own CHECK, read as Postgres would, lets *folder* in."""
    (check,) = (
        constraint
        for constraint in WorkflowRepository.__table__.constraints
        if isinstance(constraint, sa.CheckConstraint)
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
    assert _table_takes(folder)


@pytest.mark.parametrize(
    "folder",
    ["/", "/evals", "evals/", "a//b", ".", "..", "a/../b", "../b", "a/.", "a\x00b"],
)
async def test_a_path_that_leaves_the_repository_is_refused(store, call, folder):
    """Nothing is stored that names a place outside the repository, or no folder. The
    table refuses the same, but for a NUL, which no Postgres text can hold."""
    answer = await call(OWNER, "PUT", _path(), source_id=str(SOURCE), folder=folder)
    assert (answer.status_code, store.links, store.log) == (422, [], [])
    assert "\x00" in folder or not _table_takes(folder)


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
