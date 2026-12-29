"""What the Eval library may read of a committed eval, and what it is refused."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from repo_sources_api_support import (
    INSTALLATION,
    OLLAMA,
    PERMISSION,
    TREE_ROUTE,
    github_app,
    recorded,
)
from selected_reads_support import selected_rows

from ge_api import deps
from ge_api.db.tables import RepoSource
from ge_api.routers import repo_sources as routes
from ge_api.services.eval_tree import READ_BYTES, SHOWN_BYTES
from ge_core.ports.identity import Principal, Role

HEAD = recorded("commit_head")["sha"]
OLDER = "c" * 40
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
BY_ID = {"path": "evals/web", "repository_id": OLLAMA}
BY_NAME = {"path": "evals/web", "repository": "DavidBzyk/ollama"}
TOKEN = f"POST /app/installations/{INSTALLATION}/access_tokens"
HEAD_ROUTE = "GET /repos/davidbzyk/Ollama/commits/main"
KEY = "sk-ant-api03-" + "Zq7" * 31 + "AA"


def _entry(path: str, sha: str = "1", mode: str = "100644", kind: str = "blob") -> dict:
    """One entry as GitHub lists it; only a blob has a size."""
    sized = {"size": 7} if kind == "blob" else {}
    return {"path": path, "mode": mode, "type": kind, "sha": sha * 40, **sized}


LISTED = [
    _entry("evals", mode="040000", kind="tree"),
    _entry("evals/web/task/task.toml", "2"),
    _entry("evals/web/README.md"),
    _entry("evals/web/run.sh", mode="100755"),
    _entry("evals/web/.env.example"),
    _entry("evals/web/.env", "9"),
    _entry("evals/web/.env.local/notes.md", "9"),
    _entry("evals/web/task/server.pem", "9"),
    _entry("evals/web/CREDENTIALS.json", "9"),
    _entry("evals/web/task/Server.PEM", "9"),
    _entry("evals/web/.ENV.local/notes.md", "9"),
    _entry("evals/web/link.md", "9", mode="120000"),
    _entry("evals/web/vendored", "9", mode="160000", kind="commit"),
    _entry("evals/web/a\\b.md", "9"),
    _entry("evals/web-two/task/task.toml", "9"),
    _entry("evals/empty/README.md", "9"),
    _entry("evals/.env/task/task.toml", "9"),
    _entry("evals/.ENV.local/task/task.toml", "9"),
    _entry("secret-plans.md", "9"),
]


def _tree(entries: list[dict], truncated: bool = False) -> dict[str, Any]:
    """GitHub's tree at the branch's commit."""
    return {TREE_ROUTE: (200, {"tree": entries, "truncated": truncated})}


def _blob(content: bytes, sha: str = "1") -> dict[str, Any]:
    """GitHub's raw answer for one blob."""
    return {f"GET /repos/davidbzyk/Ollama/git/blobs/{sha * 40}": (200, content)}


def _readme(content: bytes) -> dict[str, Any]:
    """GitHub's answers for a README of *content*, listed at its real size."""
    entry = _entry("evals/web/README.md", "7") | {"size": len(content)}
    listed = [e for e in LISTED if e["path"] != entry["path"]]
    return _tree([*listed, entry]) | _blob(content, "7")


def _source(number: int = 1, repo: int = OLLAMA, **changed: Any) -> RepoSource:
    """One of the owner's connected repositories."""
    values = {
        "owner_id": OWNER.user_id,
        "installation_id": INSTALLATION,
        "github_repo_id": repo,
        "full_name": "davidbzyk/Ollama",
        "default_branch": "main",
        "github_user_id": 130847618,
        "manifest_path": "se.toml",
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
    }
    return RepoSource(source_id=UUID(int=number), **values | changed)


class Store:
    """A session over stored sources, holding a connection from a query to a commit."""

    def __init__(self, *rows: RepoSource) -> None:
        """Keep the stored rows."""
        self.rows = rows
        self.connected = False

    async def scalar(self, statement: Any) -> Any:
        """The first value the statement selects."""
        self.connected = True
        return next((row[0] for row in selected_rows(statement, self.rows)), None)

    async def scalars(self, statement: Any) -> list[Any]:
        """The first value of each row the statement selects."""
        self.connected = True
        return [row[0] for row in selected_rows(statement, self.rows)]

    async def get(self, _entity: Any, key: UUID, **_options: Any) -> Any:
        """The stored source with that id."""
        self.connected = True
        return next((row for row in self.rows if row.source_id == key), None)

    async def flush(self) -> None:
        """Nothing to send."""
        self.connected = True

    async def commit(self) -> None:
        """Give the connection back."""
        self.connected = False


Read = Callable[..., Any]


@pytest.fixture
def read() -> Read:
    """Ask either route as a caller, over stored sources and GitHub's answers."""

    async def send(
        asked: dict[str, Any],
        github: dict[str, Any] | None = None,
        *,
        who: Principal = OWNER,
        sources: tuple[RepoSource, ...] | None = None,
        waits: list[bool] | None = None,
    ) -> httpx.Response:
        """The file's answer when *asked* names a file, else the list's; *waits* gets
        whether each GitHub answer was waited for on a database connection."""
        app = FastAPI()
        app.include_router(routes.router)
        store = Store(*((_source(),) if sources is None else sources))
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: store
        client = github_app(_tree(LISTED) | (github or {}))
        app.dependency_overrides[deps.get_github_app] = lambda: client

        async def note(_request: httpx.Request) -> None:
            """Note whether a connection is held as GitHub is asked."""
            if waits is not None:
                waits.append(store.connected)

        client._client.event_hooks["request"].append(note)
        path = "/repo-sources/eval-tree" + ("/file" if "file" in asked else "")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as caller:
            return await caller.get(path, params=asked)

    return send


@pytest.mark.parametrize("receipt", [BY_ID, BY_NAME])
async def test_the_list_holds_only_the_evals_own_safe_files(read, receipt):
    """Links, submodules, secrets, unsafe names and every other folder stay out."""
    answer = await read(receipt)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "source_id": str(UUID(int=1)),
        "full_name": "davidbzyk/Ollama",
        "path": "evals/web",
        "revision": HEAD,
        "files": [
            {"path": "task/task.toml", "size": 7},
            {"path": "README.md", "size": 7},
            {"path": "run.sh", "size": 7},
            {"path": ".env.example", "size": 7},
        ],
    }


@pytest.mark.parametrize(
    "file",
    [
        ".env",
        ".env.local/notes.md",
        "task/server.pem",
        "CREDENTIALS.json",
        "task/Server.PEM",
        ".ENV.local/notes.md",
        "link.md",
        "vendored",
        "a\\b.md",
        "../web-two/task/task.toml",
        "../../secret-plans.md",
        "/README.md",
        "gone.md",
    ],
)
async def test_a_file_the_list_leaves_out_cannot_be_read(read, file):
    """GitHub would have answered with the content, so the 404 is the reader's own."""
    asked = BY_ID | {"revision": HEAD, "file": file}
    answer = await read(asked, _blob(b"private", "9"))
    assert answer.status_code == 404, answer.text


@pytest.mark.parametrize("asked", [{}, {"file": "README.md"}])
async def test_a_moved_branch_is_refused_before_its_tree_is_read(read, asked):
    """The tree route would answer 500, a 502 here, were it asked."""
    answer = await read(
        BY_ID | {"revision": OLDER} | asked, {TREE_ROUTE: (500, {}), **_blob(b"old")}
    )
    assert answer.status_code == 409, answer.text
    assert HEAD in answer.json()["detail"]


@pytest.mark.parametrize("who", [STRANGER, ADMIN])
@pytest.mark.parametrize("receipt", [BY_ID, BY_NAME])
async def test_nobody_else_reaches_the_owners_repository(read, who, receipt):
    """An admin included, and GitHub is not asked: its token route would give a 502."""
    answer = await read(receipt, {TOKEN: (500, {})}, who=who)
    assert answer.status_code == 404, answer.text


async def test_an_owner_who_lost_access_on_github_reads_nothing(read):
    """The connection is still stored; GitHub's answer now decides."""
    answer = await read(BY_ID, {PERMISSION: (404, {})})
    assert answer.status_code == 409
    assert "no longer has access" in answer.json()["detail"]


RENAMED = {
    f"GET /repositories/{OLLAMA}": (
        200,
        {**recorded("repository"), "full_name": "davidbzyk/new"},
    ),
    "GET /repos/davidbzyk/new/collaborators/davidbzyk/permission": (
        200,
        recorded("collaborator_permission_admin"),
    ),
    "GET /repos/davidbzyk/new/commits/main": (200, recorded("commit_head")),
    TREE_ROUTE.replace("Ollama", "new"): (200, {"tree": LISTED}),
}


async def test_an_id_follows_a_rename_and_an_old_name_does_not(read):
    """The repository stored under the receipt's name is another one on GitHub now."""
    by_id = await read(BY_ID, RENAMED)
    assert (by_id.status_code, by_id.json()["full_name"]) == (200, "davidbzyk/new")
    assert (await read(BY_NAME, RENAMED)).status_code == 404


@pytest.mark.parametrize(
    ("asked", "github"),
    [
        (BY_ID, {}),
        (BY_NAME, {}),
        (BY_ID, RENAMED),
        (BY_ID | {"revision": HEAD, "file": "README.md"}, _blob(b"text")),
    ],
)
async def test_no_connection_is_held_while_github_answers(read, asked, github):
    """GitHub can take long, and every other request needs the pool."""
    waits: list[bool] = []
    answer = await read(asked, github, waits=waits)
    assert answer.status_code == 200, answer.text
    assert waits and not any(waits)


async def test_a_name_two_connections_share_is_not_guessed(read):
    """The receipt's id still tells them apart."""
    both = (_source(1), _source(2, repo=5))
    assert (await read(BY_NAME, sources=both)).status_code == 404
    by_id = await read(BY_ID, sources=both)
    assert by_id.json()["source_id"] == str(UUID(int=1))


@pytest.mark.parametrize(
    "path", ["evals/empty", "evals/gone", "evals/.env", "evals/.ENV.local"]
)
async def test_a_folder_without_a_readable_task_is_no_eval(read, path):
    """`task/task.toml` makes the folder an eval, unless a dotenv name hides it."""
    assert (await read(BY_ID | {"path": path})).status_code == 404


async def test_a_tree_github_cuts_short_is_refused(read):
    """Part of a list would look like the whole eval."""
    answer = await read(BY_ID, _tree(LISTED, truncated=True))
    assert answer.status_code == 409
    assert "truncated" in answer.json()["detail"]


async def test_an_empty_repository_is_refused(read):
    """GitHub answers 409 for the commit of a branch that has none."""
    assert (await read(BY_ID, {HEAD_ROUTE: (409, {})})).status_code == 409


@pytest.mark.parametrize(
    "asked",
    [
        {"path": "evals/web"},
        BY_ID | {"path": "evals/web/task"},
        BY_ID | {"path": "evals/.."},
        BY_ID | {"path": "src/web"},
        BY_ID | {"path": "evals/a\\b"},
        BY_ID | {"revision": "main"},
        BY_ID | {"revision": HEAD[:12]},
        BY_ID | {"file": "README.md"},
        {"path": "evals/web", "repository": "davidbzyk/Ollama/../x"},
    ],
)
async def test_a_malformed_request_is_refused(read, asked):
    """A file read without its revision is one of them."""
    assert (await read(asked)).status_code == 422


async def test_a_file_is_read_with_its_credentials_masked(read):
    """The rest of the text is as committed."""
    answer = await read(
        BY_ID | {"revision": HEAD, "file": "README.md"},
        _blob(f"héllo\nkey {KEY}\n".encode()),
    )
    assert answer.status_code == 200, answer.text
    shown = answer.json()
    assert shown["text"].startswith("héllo\nkey ")
    assert KEY not in shown["text"]
    assert (shown["binary"], shown["truncated"], shown["size"]) == (False, False, 7)


async def test_a_binary_file_has_no_text(read):
    """Its size is still given."""
    answer = await read(
        BY_ID | {"revision": HEAD, "file": "README.md"}, _blob(b"\x89PNG\0\0")
    )
    assert answer.json() == {
        "path": "README.md",
        "size": 7,
        "binary": True,
        "truncated": False,
        "text": None,
    }


async def test_a_large_file_is_cut_after_a_credential_across_the_cut_is_masked(read):
    """Half a key matches no rule, so the text is masked before it is cut."""
    lines = ("word " * 15 + "\n").encode()
    before = (lines * (SHOWN_BYTES // len(lines) + 1))[: SHOWN_BYTES - 20]
    answer = await read(
        BY_ID | {"revision": HEAD, "file": "README.md"},
        _blob(before + b"\n" + KEY.encode() + b"\n" + lines * 9),
    )
    shown = answer.json()
    assert shown["truncated"] is True
    assert len(shown["text"].encode()) == SHOWN_BYTES
    assert KEY[:12] not in shown["text"]


def _across_the_read(block: str) -> bytes:
    """Keys, whose masks bring the end into view, then *block* ending 10 bytes past
    what is read."""
    room = READ_BYTES + 10 - len(block.encode())
    keys = (KEY + "\n") * (room // len(KEY + "\n"))
    return (keys + "\n" * (room - len(keys)) + block).encode()


@pytest.mark.parametrize(
    "block",
    [
        "-----BEGIN PRIVATE KEY-----\n"
        + "private\n" * 99
        + "-----END PRIVATE KEY-----",
        '{"client_secret": "' + "private " * 99 + '"}',
    ],
)
async def test_a_credential_the_read_cuts_is_left_out(read, block):
    """Without its end no rule masks it, and the masked keys make room to show it."""
    answer = await read(
        BY_ID | {"revision": HEAD, "file": "README.md"},
        _readme(_across_the_read(block)),
    )
    shown = answer.json()
    assert "[redacted:" in shown["text"]
    assert "private" not in shown["text"]
    assert shown["truncated"] is True


async def test_an_early_quote_does_not_cut_a_large_file_short(read):
    """An open quote may start a secret, but not one half the read long."""
    rows = b'"id","name"\n' + b"1,2,3,4\n" * (READ_BYTES // 8)
    answer = await read(BY_ID | {"revision": HEAD, "file": "README.md"}, _readme(rows))
    assert answer.json()["text"].encode() == rows[:SHOWN_BYTES]


@pytest.mark.parametrize(
    "content",
    [
        b"a" * (SHOWN_BYTES - 1) + "€".encode(),
        _across_the_read("€" * 9 + "\n" * 9),
    ],
)
async def test_a_character_across_a_cut_is_dropped_whole(read, content):
    """At the display's cut and at the read's."""
    answer = await read(
        BY_ID | {"revision": HEAD, "file": "README.md"}, _readme(content)
    )
    shown = answer.json()["text"]
    assert "\ufffd" not in shown
    assert len(shown.encode()) < SHOWN_BYTES
