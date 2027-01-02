"""Owner-only EDD proxy routes: claims, board ids, and who is told of a change."""

from __future__ import annotations

import asyncio
import gzip
import json
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from test_refinement_presses import SWITCH, Presses
from test_refinement_routes import (
    ADMIN,
    NOW,
    OWNER,
    SERVICE_URL,
    SHAREE,
    _claim,
    _Google,
)
from test_repo_tree_scan import _ACCESS, _ARCHIVE, _SHA, _archive, _GitHub
from test_repo_tree_scan import public_github as public_github  # noqa: F401 -- fixture

from ge_api import deps
from ge_api.db.tables import RepoSource
from ge_api.routers import refinement_edd, refinement_repo_scan
from ge_api.services import refinement_service
from ge_api.services.refinement_service import RefinementService
from ge_api.settings import ApiSettings
from ge_cli_core import harness_package
from ge_core import github_app
from ge_core.ports.identity import Principal

BOARD = "board-1"
ONE = f"/refinement/edd/boards/{BOARD}"
SCAN = f"{ONE}/repos/scan-repo"
GENERATE = f"{ONE}/generate"
REPO = "Repo.v1-2"
REMOVE = f"{ONE}/repos/{REPO}"
SOURCE, SECOND = str(UUID(int=20)), str(UUID(int=21))
SELECTOR = {"repo_source_id": SOURCE, "folder": "app", "ref": "topic/ui"}
ACTIONS = [
    ("POST", SCAN, SELECTOR),
    ("POST", GENERATE, {"repos": [SELECTOR]}),
    ("DELETE", REMOVE, None),
]
PRIVATE = "print('private source')"
BRIEF = f"{ONE}/brief"
DOCUMENT = {"id": BOARD, "name": "Nightly"}
PREVIEWS = [BRIEF, f"{ONE}/validate", f"{ONE}/scaffold-preview"]
REPO_ROOT = Path(__file__).resolve().parents[3]


class Boards(Presses):
    """The app with the EDD router mounted over the same mocked service."""

    github: _GitHub | None = None

    async def ask(
        self,
        method: str,
        path: str,
        body: Any = None,
        who: Any = OWNER,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """What one person's browser gets for one EDD call."""
        settings = ApiSettings(_env_file=None, **self.settings)  # type: ignore[call-arg]
        app = FastAPI()
        app.include_router(refinement_edd.router)
        app.state.api_settings = settings
        app.state.services = self.services
        if self.github:
            app.state.github_app = self.github.app
        app.state.refinement_service = RefinementService(
            settings, httpx.MockTransport(self._service)
        )
        app.dependency_overrides[deps.get_current_user] = lambda: who
        app.dependency_overrides[deps.get_session] = lambda: self.store
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.request(method, path, json=body, headers=headers)


@pytest.fixture
def boards(monkeypatch: pytest.MonkeyPatch) -> Boards:
    """An answering service behind the EDD router."""
    monkeypatch.setattr(refinement_service, "CloudRunIdentityTokenProvider", _Google)
    return Boards()


async def test_a_preview_claim_may_not_act(boards: Boards) -> None:
    """Break: a preview signed as allowed to act, or a page told of a preview."""
    boards.answer = lambda _request: httpx.Response(200, json=DOCUMENT)
    answer = await boards.ask("POST", BRIEF, {"stage": "design_and_build"})

    (call,) = boards.calls
    claim = _claim(call)
    assert (call.method, str(call.url)) == (
        "POST",
        f"{SERVICE_URL}/v1/edd/boards/{BOARD}/brief",
    )
    assert json.loads(call.content) == {"stage": "design_and_build"}
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        False,
        [],
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)
    assert boards.store.log == ["call"]


def _ok(request: httpx.Request) -> httpx.Response:
    """The service's board document, naming a change on a stored write."""
    headers = {"X-Refinement-Changed": "evals"} if request.method != "GET" else {}
    return httpx.Response(200, json=DOCUMENT, headers=headers)


@pytest.mark.parametrize(
    ("method", "path", "body", "upstream", "may_act", "notified"),
    [
        ("GET", "/refinement/edd/templates", None, "/v1/edd/templates", False, False),
        ("GET", "/refinement/edd/boards", None, "/v1/edd/boards", False, False),
        ("POST", "/refinement/edd/boards", {"name": "N"}, "/v1/edd/boards", True, True),
        ("GET", ONE, None, f"/v1/edd/boards/{BOARD}", False, False),
        ("PUT", ONE, {"name": "N"}, f"/v1/edd/boards/{BOARD}", True, True),
        ("DELETE", ONE, None, f"/v1/edd/boards/{BOARD}", True, True),
        (
            "POST",
            f"{ONE}/iterations",
            {"summary": "ran"},
            f"/v1/edd/boards/{BOARD}/iterations",
            True,
            True,
        ),
        (
            "POST",
            f"{ONE}/validate",
            {},
            f"/v1/edd/boards/{BOARD}/validate",
            False,
            False,
        ),
        (
            "POST",
            f"{ONE}/scaffold-preview",
            {},
            f"/v1/edd/boards/{BOARD}/scaffold-preview",
            False,
            False,
        ),
    ],
)
async def test_each_route_forwards_with_its_own_claim(
    boards: Boards,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    upstream: str,
    may_act: bool,
    notified: bool,
) -> None:
    """Break: a route sent as another method, allowed to act when it only reads,
    or a page told of a preview."""
    boards.answer = _ok
    answer = await boards.ask(method, path, body)
    (call,) = boards.calls
    assert (answer.status_code, call.method, str(call.url)) == (
        200,
        method,
        SERVICE_URL + upstream,
    )
    assert _claim(call)["may_act"] is may_act
    assert ("notify" in " ".join(boards.store.log)) is notified


@pytest.mark.parametrize("path", PREVIEWS)
async def test_a_preview_with_no_body_is_still_a_post(
    boards: Boards, path: str
) -> None:
    """Break: a preview sent upstream as a GET because the browser sent no body."""
    boards.answer = _ok
    answer = await boards.ask("POST", path)
    (call,) = boards.calls
    assert (answer.status_code, call.method) == (200, "POST")
    # A missing body means the defaults, which the service reads from an object.
    assert isinstance(json.loads(call.content), dict)


@pytest.mark.parametrize("path", PREVIEWS)
@pytest.mark.parametrize("code", [409, 422])
async def test_a_refused_preview_keeps_the_services_sentence(
    boards: Boards, path: str, code: int
) -> None:
    """Break: the service's refusal of a preview reported as the service being down."""
    boards.answer = lambda _request: httpx.Response(
        code, json={"error": "refused", "summary": "The board has no entry node."}
    )
    answer = await boards.ask("POST", path, {})
    assert (answer.status_code, answer.json()) == (
        code,
        {"detail": "The board has no entry node."},
    )


@pytest.mark.parametrize("path", PREVIEWS)
async def test_a_preview_of_no_board_is_a_missing_board(
    boards: Boards, path: str
) -> None:
    """Break: a preview of a deleted board reported as the service being down."""
    boards.answer = lambda _request: httpx.Response(404, json={"error": "not_found"})
    answer = await boards.ask("POST", path, {})
    assert (answer.status_code, answer.json()) == (404, {"detail": "Board not found"})


async def test_a_candidate_board_is_validated_as_sent(boards: Boards) -> None:
    """Break: a field of the candidate dropped, or a default added to it."""
    boards.answer = _ok
    sent = {"graph": {"nodes": [{"id": "a"}], "edges": []}, "port_base": 9000}
    await boards.ask("POST", f"{ONE}/validate", sent)
    await boards.ask("POST", f"{ONE}/validate", {"name": "N"})
    assert [json.loads(call.content) for call in boards.calls] == [sent, {"name": "N"}]


@pytest.mark.parametrize("path", PREVIEWS[1:])
async def test_a_bad_port_never_reaches_the_service(boards: Boards, path: str) -> None:
    """Break: a port no sandbox can use forwarded upstream."""
    answer = await boards.ask("POST", path, {"port_base": 80})
    assert (answer.status_code, boards.calls) == (422, [])


@pytest.mark.parametrize("board_id", ["Bad.Id", "-board", "board%20one"])
async def test_a_bad_board_id_never_reaches_the_service(
    boards: Boards, board_id: str
) -> None:
    """Break: an id that is not plain text in an address forwarded upstream."""
    answer = await boards.ask("GET", f"/refinement/edd/boards/{board_id}")
    assert (answer.status_code, answer.json()) == (404, {"detail": "Board not found"})
    assert boards.calls == []


async def test_a_refused_new_board_keeps_the_services_sentence(boards: Boards) -> None:
    """Break: an id the service refuses on create reported as the service being down."""
    boards.answer = lambda _request: httpx.Response(422, json={"error": "bad_request"})
    answer = await boards.ask("POST", "/refinement/edd/boards", {"id": "Bad Id"})
    assert (answer.status_code, answer.json()) == (
        422,
        {"detail": refinement_service.NOT_ACCEPTED},
    )


async def test_an_upstream_miss_is_a_missing_board(boards: Boards) -> None:
    """Break: the service's not_found turned into the app being down."""
    boards.answer = lambda _request: httpx.Response(404, json={"error": "not_found"})
    answer = await boards.ask("PUT", ONE, {"name": "N"})
    assert answer.status_code == 404
    assert "Board not found" in answer.text


async def test_a_missing_address_is_the_service_being_down(boards: Boards) -> None:
    """Break: an older service without the route reported as a missing board."""
    boards.answer = lambda _request: httpx.Response(404, json={"error": "unknown"})
    answer = await boards.ask("GET", ONE)
    assert answer.status_code == 503


async def test_a_switched_off_service_is_an_unknown_route(boards: Boards) -> None:
    """Break: the routes answering while refinement has no address."""
    boards.settings["refinement_service_url"] = ""
    answer = await boards.ask("GET", "/refinement/edd/boards")
    assert (answer.status_code, boards.calls) == (404, [])


async def test_a_key_cannot_change_a_board(boards: Boards) -> None:
    """Break: an API key accepted for a stored change."""
    boards.services.settings.identity.api_key_prefix = "se_"
    answer = await boards.ask(
        "POST",
        "/refinement/edd/boards",
        {"name": "N"},
        headers={"Authorization": "Bearer se_live"},
    )
    assert (answer.status_code, boards.calls) == (403, [])


@pytest.mark.parametrize(
    ("method", "path", "body"), [("GET", "/refinement/edd/boards", None), *ACTIONS]
)
async def test_nobody_signed_in_is_refused(
    boards: Boards, method: str, path: str, body: Any
) -> None:
    """Break: a board list given to a caller the app does not know."""

    def nobody() -> Principal:
        """The app's answer when no session is present."""
        raise HTTPException(401)

    settings = ApiSettings(_env_file=None, **boards.settings)  # type: ignore[call-arg]
    app = FastAPI()
    app.include_router(refinement_edd.router)
    app.state.api_settings = settings
    app.dependency_overrides[deps.get_current_user] = nobody
    app.dependency_overrides[deps.get_session] = lambda: boards.store
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        answer = await client.request(method, path, json=body)
    assert answer.status_code == 401


async def test_a_sharee_is_signed_as_themselves(boards: Boards) -> None:
    """Break: a claim that grants action, or names the workflow's owner."""
    boards.answer = _ok
    await boards.ask("GET", "/refinement/edd/boards", who=SHAREE)
    claim = _claim(boards.calls[0])
    assert (claim["sub"], claim["owner"], claim["may_act"]) == (
        SHAREE.user_id,
        SHAREE.user_id,
        False,
    )


def test_the_document_lists_the_edd_routes() -> None:
    """Break: a route left out of the app, whose committed document this reads."""
    document = json.loads((REPO_ROOT / "services/api/openapi.json").read_text())
    one = "/refinement/edd/boards/{board_id}"
    assert {
        f"{method.upper()} {path}"
        for path, item in document["paths"].items()
        if path.startswith("/refinement/edd")
        for method in item
    } == {
        "GET /refinement/edd/templates",
        "GET /refinement/edd/boards",
        "POST /refinement/edd/boards",
        f"GET {one}",
        f"PUT {one}",
        f"DELETE {one}",
        f"POST {one}/iterations",
        f"POST {one}/repos/scan-repo",
        f"POST {one}/generate",
        f"DELETE {one}/repos/{{repo_id}}",
        f"POST {one}/brief",
        f"POST {one}/validate",
        f"POST {one}/scaffold-preview",
    }


def _assert_documented(answer: httpx.Response) -> None:
    """Check the returned status against the committed operation for this request."""
    request = answer.request
    path = request.url.path.replace(BOARD, "{board_id}").replace(REPO, "{repo_id}")
    document = json.loads((REPO_ROOT / "services/api/openapi.json").read_text())
    operation = document["paths"][path][request.method.lower()]
    assert str(answer.status_code) in operation["responses"]


@pytest.mark.parametrize(("method", "path", "body"), ACTIONS[:2])
async def test_unconfigured_github_response_is_documented(
    boards: Boards, method: str, path: str, body: dict[str, Any]
) -> None:
    """Both GitHub actions declare the refusal returned without a GitHub App."""
    answer = await boards.ask(method, path, body)
    assert answer.status_code == 503
    assert not boards.calls
    _assert_documented(answer)


@pytest.fixture
async def connected(
    boards: Boards, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_GitHub]:
    """Give the owner two repositories served by a GitHub mock transport."""
    monkeypatch.setattr(github_app, "app_jwt", lambda _config: "test-app-jwt")
    github = _GitHub()
    boards.github = github
    github.routes[_ARCHIVE] = (
        200,
        _archive(
            {
                "app/main.py": PRIVATE.encode(),
                "app/.env": b"SECRET=hidden",
                "other.py": b"pass",
            }
        ),
    )
    for source, repo in [(SOURCE, 22), (SECOND, 23)]:
        boards.store.rows.append(
            RepoSource(
                source_id=UUID(source),
                owner_id=OWNER.user_id,
                installation_id=11,
                github_repo_id=repo,
                github_user_id=33,
                full_name=f"stored/old-{repo}",
                default_branch="old",
                manifest_path="se.toml",
                created_at=NOW,
            )
        )
    github.routes.update(
        {
            "/repositories/23": (
                200,
                {
                    "id": 23,
                    "full_name": "owner/tools",
                    "default_branch": "stable",
                    "private": True,
                },
            ),
            "/repos/owner/tools/collaborators/alice/permission": (
                200,
                {"permission": "read"},
            ),
            "/repos/owner/tools/git/ref/heads/stable": (
                200,
                {"object": {"sha": "b" * 40}},
            ),
            "/repos/owner/tools/tarball/" + "b" * 40: (
                200,
                _archive({"tool.py": b"pass"}),
            ),
        }
    )
    boards.answer = _ok
    async with github.client:
        yield github


async def test_scan_attaches_filtered_branch(
    boards: Boards, connected: _GitHub
) -> None:
    """Send the authorized folder and branch tip under an acting owner claim."""
    connected.routes.pop("/repos/owner/repo/git/ref/heads/main")
    answer = await boards.ask(
        "POST", SCAN, {**SELECTOR, "role": "template", "notes": "seed"}
    )
    assert (answer.status_code, answer.json()) == (200, DOCUMENT)
    (call,) = boards.calls
    assert (call.method, call.url.path) == (
        "POST",
        f"/v1/edd/boards/{BOARD}/repos/scan-tree",
    )
    claim = _claim(call)
    assert (claim["sub"], claim["owner"], claim["may_act"], claim["workflows"]) == (
        OWNER.user_id,
        OWNER.user_id,
        True,
        [],
    )
    assert json.loads(call.content) == {
        "repo_name": "owner/repo",
        "files": {"main.py": PRIVATE},
        "source_id": SOURCE,
        "commit_sha": _SHA,
        "logical_path": f"{SOURCE}/branch/topic%2Fui/app",
        "role": "template",
        "notes": "seed",
    }
    assert boards.store.log == [
        "read",
        "commit",
        "call",
        "notify refinement_evals:owner",
        "commit",
    ]


@pytest.mark.parametrize("placeholder", [None, False])
async def test_generate_from_owner_sources(
    boards: Boards, connected: _GitHub, placeholder: bool | None
) -> None:
    """Keep source order and omitted roles in the generation request."""
    sent: dict[str, Any] = {"repos": [{"repo_source_id": SECOND}, SELECTOR]}
    if placeholder is not None:
        sent["include_agent_placeholder"] = placeholder
    answer = await boards.ask("POST", GENERATE, sent)
    assert answer.status_code == 200
    (call,) = boards.calls
    assert (call.method, call.url.path, _claim(call)["may_act"]) == (
        "POST",
        f"/v1/edd/boards/{BOARD}/generate-from-trees",
        True,
    )
    assert json.loads(call.content) == {
        "repos": [
            {
                "source_id": SECOND,
                "repo_name": "owner/tools",
                "logical_path": f"{SECOND}/default",
                "commit_sha": "b" * 40,
                "files": {"tool.py": "pass"},
                "notes": "",
            },
            {
                "source_id": SOURCE,
                "repo_name": "owner/repo",
                "logical_path": f"{SOURCE}/branch/topic%2Fui/app",
                "commit_sha": _SHA,
                "files": {"main.py": PRIVATE},
                "notes": "",
            },
        ],
        "include_agent_placeholder": placeholder is None,
    }
    assert boards.store.log == [
        "read",
        "commit",
        "read",
        "commit",
        "call",
        "notify refinement_evals:owner",
        "commit",
    ]


@pytest.mark.parametrize("repo", [REPO, "a" * 129])
async def test_remove_uses_board_repo_id_without_github(
    boards: Boards, repo: str
) -> None:
    """Leave ID length to the service and notify once after removal."""
    boards.answer = _ok
    answer = await boards.ask("DELETE", f"{ONE}/repos/{repo}")
    assert answer.status_code == 200
    (call,) = boards.calls
    assert (call.method, call.url.path, call.content, _claim(call)["may_act"]) == (
        "DELETE",
        f"/v1/edd/boards/{BOARD}/repos/{repo}",
        b"",
        True,
    )
    assert boards.store.log == ["call", "notify refinement_evals:owner", "commit"]


@pytest.mark.parametrize(("method", "path", "body"), ACTIONS)
async def test_repo_writes_require_browser_session(
    boards: Boards, connected: _GitHub, method: str, path: str, body: Any
) -> None:
    """An API key cannot use a connected repo or change a board."""
    answer = await boards.ask(
        method, path, body, headers={"Authorization": "Bearer se_live"}
    )
    assert (answer.status_code, boards.calls, boards.store.log) == (403, [], [])


@pytest.mark.parametrize(("method", "path", "body"), ACTIONS)
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("readable", [True, False])
async def test_repo_success_notifies_once(
    boards: Boards,
    connected: _GitHub,
    method: str,
    path: str,
    body: Any,
    named: bool,
    readable: bool,
) -> None:
    """Notify once on a 200 even without a change header or readable body."""
    headers = {"X-Refinement-Changed": "evals"} if named else {}
    content = json.dumps(DOCUMENT) if readable else PRIVATE
    boards.answer = lambda _: httpx.Response(200, content=content, headers=headers)
    answer = await boards.ask(method, path, body)
    assert answer.status_code == (200 if readable else 503)
    assert PRIVATE not in answer.text
    assert boards.store.log[boards.store.log.index("call") :] == [
        "call",
        "notify refinement_evals:owner",
        "commit",
    ]


@pytest.mark.parametrize(
    ("path", "body"), [(SCAN, SELECTOR), (GENERATE, {"repos": [SELECTOR]})]
)
async def test_admin_cannot_scan_another_owners_source(
    boards: Boards, connected: _GitHub, path: str, body: Any
) -> None:
    """A foreign owner source is missing even for an admin."""
    answer = await boards.ask("POST", path, body, who=ADMIN)
    assert (answer.status_code, boards.calls, connected.archives) == (404, [], 0)


@pytest.mark.parametrize("resource", ["/repositories/22", _ARCHIVE])
@pytest.mark.parametrize("path", [SCAN, GENERATE])
async def test_github_resource_disappears_during_scan(
    boards: Boards, connected: _GitHub, resource: str, path: str
) -> None:
    """A missing repository or archive stops the write with a conflict."""
    connected.routes[resource] = (404, PRIVATE.encode())
    generation = {"repos": [{"repo_source_id": SECOND}, SELECTOR]}
    answer = await boards.ask("POST", path, SELECTOR if path == SCAN else generation)
    assert answer.status_code == 409
    assert PRIVATE not in answer.text
    assert not boards.calls
    assert not any(entry.startswith("notify") for entry in boards.store.log)
    assert connected.revoked == (1 if path == SCAN else 2)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("foreign", 404),
        ("revoked", 409),
        ("branch", 409),
        ("down", 502),
        ("app_limit", 502),
        ("archive", 422),
    ],
)
async def test_invalid_second_source_prevents_generation(
    boards: Boards, connected: _GitHub, failure: str, code: int
) -> None:
    """A failed second scan keeps both trees out of refinement."""
    if failure == "foreign":
        for row in boards.store.rows:
            if isinstance(row, RepoSource) and row.source_id == UUID(SOURCE):
                row.owner_id = SHAREE.user_id
    elif failure == "revoked":
        connected.routes[_ACCESS] = (200, {"permission": "none"})
    elif failure == "branch":
        connected.routes.pop("/repos/owner/repo/git/ref/heads/topic/ui")
    elif failure == "down":
        connected.routes[_ARCHIVE] = (503, PRIVATE.encode())
    elif failure == "app_limit":
        connected.routes[_ARCHIVE] = (429, PRIVATE.encode())
    else:
        connected.routes[_ARCHIVE] = (200, PRIVATE.encode())
    sent = {"repos": [{"repo_source_id": SECOND}, SELECTOR]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, boards.calls) == (code, [])
    assert boards.store.log[:3] == ["read", "commit", "read"]
    assert PRIVATE not in answer.text
    assert not any(entry.startswith("notify") for entry in boards.store.log)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (SCAN, {"repo_source_id": "bad"}),
        (SCAN, {**SELECTOR, "role": "owner"}),
        (SCAN, {**SELECTOR, "files": {}}),
        (SCAN, {**SELECTOR, "folder": "../root"}),
        (GENERATE, {"repos": []}),
        (GENERATE, {"repos": [{**SELECTOR, "commit_sha": _SHA}]}),
        (GENERATE, {"repos": [SELECTOR], "repo_ids": ["id"]}),
    ],
)
async def test_invalid_repo_request(
    boards: Boards, connected: _GitHub, path: str, body: Any
) -> None:
    """Refuse client-supplied tree data and malformed selectors before a scan."""
    answer = await boards.ask("POST", path, body)
    assert (answer.status_code, boards.calls, connected.archives) == (422, [], 0)


@pytest.mark.parametrize(
    "path",
    [f"{ONE}/repos/.invalid", f"{ONE}/repos/id%3Fquery", REMOVE.replace(BOARD, "Bad")],
)
async def test_bad_repo_address(boards: Boards, path: str) -> None:
    """Do not forward an unsafe repository or board ID."""
    answer = await boards.ask("DELETE", path)
    assert (answer.status_code, boards.calls) == (404, [])


@pytest.mark.parametrize(
    ("path", "body"), [(SCAN, SELECTOR), (GENERATE, {"repos": [SELECTOR]})]
)
@pytest.mark.parametrize("code", [402, 404, 409, 422, 503])
async def test_repo_refusal_hides_file_text(
    boards: Boards,
    connected: _GitHub,
    caplog: pytest.LogCaptureFixture,
    path: str,
    body: Any,
    code: int,
) -> None:
    """A service refusal must not echo a source line via a printable summary or logs."""
    boards.answer = lambda _: httpx.Response(
        code,
        json={
            "error": "not_found" if code == 404 else "bad_request",
            "summary": PRIVATE,
        },
    )
    answer = await boards.ask("POST", path, body)
    assert answer.status_code == code
    assert PRIVATE not in answer.text and PRIVATE not in caplog.text
    assert len(boards.calls) == 1
    _assert_documented(answer)


@pytest.mark.parametrize("code", [402, 404, 409, 422, 503])
async def test_removal_refusal_is_documented(boards: Boards, code: int) -> None:
    """Removal also exposes the refinement write statuses without using GitHub."""
    boards.answer = lambda _: httpx.Response(
        code, json={"error": "not_found" if code == 404 else "bad_request"}
    )
    answer = await boards.ask("DELETE", REMOVE)
    assert answer.status_code == code
    _assert_documented(answer)


async def test_headerless_workflow_success_keeps_its_own_notification_rule(
    boards: Boards,
) -> None:
    """A workflow press still needs the change header to name its updates."""
    boards.answer = lambda _: httpx.Response(200, json={"format": 1, "lanes": []})
    answer = await boards.press(OWNER, *SWITCH)
    assert answer.status_code == 200
    assert not any(entry.startswith("notify") for entry in boards.store.log)


async def test_sibling_branch_and_folder_keep_distinct_identities(
    boards: Boards, connected: _GitHub
) -> None:
    """A branch slash cannot turn a second shelf into a refresh of the first."""
    connected.routes["/repos/owner/repo/git/ref/heads/topic"] = (
        200,
        {"object": {"sha": _SHA}},
    )
    connected.routes[_ARCHIVE] = (
        200,
        _archive({"app/main.py": b"pass", "ui/app/main.py": b"pass"}),
    )
    sibling = {**SELECTOR, "ref": "topic", "folder": "ui/app"}
    for pair in ([SELECTOR, sibling], [sibling, SELECTOR]):
        answer = await boards.ask("POST", GENERATE, {"repos": pair})
        assert answer.status_code == 200
    paths = [
        [r["logical_path"] for r in json.loads(call.content)["repos"]]
        for call in boards.calls
    ]
    assert paths[0] == [
        f"{SOURCE}/branch/topic%2Fui/app",
        f"{SOURCE}/branch/topic/ui/app",
    ]
    assert paths[1] == paths[0][::-1]


async def test_scan_capacity_covers_the_board_write(
    boards: Boards, connected: _GitHub
) -> None:
    """One owner cannot fill both slots or start another scan while sending trees."""
    first, second, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold(request: httpx.Request) -> httpx.Response:
        """Keep two owners' trees in flight until the exercise ends."""
        if len(boards.calls) <= 2:
            (first if len(boards.calls) == 1 else second).set()
            await release.wait()
        return _ok(request)

    for row in boards.store.rows:
        if isinstance(row, RepoSource) and row.source_id == UUID(SECOND):
            row.owner_id = SHAREE.user_id
    boards.answer = hold
    generate = {"repos": [{"repo_source_id": SECOND}]}
    async with asyncio.timeout(0.9), asyncio.TaskGroup() as tasks:
        try:
            scan = tasks.create_task(boards.ask("POST", SCAN, SELECTOR))
            await first.wait()
            other = tasks.create_task(
                boards.ask("POST", GENERATE, generate, who=SHAREE)
            )
            await second.wait()
            full = await boards.ask("POST", SCAN, SELECTOR, who=ADMIN)
            scan.cancel()
            await asyncio.gather(scan, return_exceptions=True)
            busy = await boards.ask(
                "POST", SCAN, {"repo_source_id": SECOND}, who=SHAREE
            )
            again = await boards.ask("POST", SCAN, SELECTOR)
        finally:
            release.set()
    assert (full.status_code, busy.status_code, again.status_code) == (429, 429, 200)
    assert other.result().status_code == 200
    assert boards.store.log.count("read") == 3
    assert connected.revoked == 3
    assert boards.store.log.count("notify refinement_evals:owner") == 1


async def test_generation_rejects_too_many_selections_before_github(
    boards: Boards, connected: _GitHub
) -> None:
    """Do not start fetching a board the service cannot accept."""
    sent = {"repos": [{**SELECTOR, "folder": f"app{i}"} for i in range(101)]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.archives, boards.calls) == (422, 0, [])


@pytest.mark.parametrize(
    ("path", "count", "size", "scans"),
    [(GENERATE, 1667, 0, 3), (GENERATE, 16, 166_666, 3), (SCAN, 32, 250_000, 1)],
)
async def test_stops_at_the_first_tree_over_budget(
    boards: Boards,
    connected: _GitHub,
    path: str,
    count: int,
    size: int,
    scans: int,
) -> None:
    """Count paths as well as contents before sending a scan or a whole board."""
    files = dict.fromkeys((f"app/src/module_{i}.py" for i in range(count)), b"x" * size)
    connected.routes[_ARCHIVE] = (200, _archive(files))
    refs = ["topic/ui", "main", "release", "legacy"]
    for index, ref in enumerate(refs):
        revision = f"{index + 1:040x}"
        connected.routes[f"/repos/owner/repo/git/ref/heads/{ref}"] = (
            200,
            {"object": {"sha": revision}},
        )
        connected.routes[f"/repos/owner/repo/tarball/{revision}"] = connected.routes[
            _ARCHIVE
        ]
    generation = {"repos": [{**SELECTOR, "ref": ref} for ref in refs]}
    sent = SELECTOR if path == SCAN else generation
    answer = await boards.ask("POST", path, sent)
    assert (answer.status_code, connected.archives, boards.calls) == (422, scans, [])
    assert connected.revoked == 1


@pytest.mark.parametrize(("files", "chars"), [(1, 100), (2, 15)])
async def test_generation_stops_inside_the_second_archive(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    files: int,
    chars: int,
) -> None:
    """After tool.py, x.py exceeds the remaining file or character budget."""
    monkeypatch.setattr(refinement_repo_scan, "_MAX_FILES", files)
    monkeypatch.setattr(refinement_repo_scan, "_MAX_CHARS", chars)
    connected.routes[_ARCHIVE] = (
        200,
        _archive({"app/x.py": "é".encode(), "app/later.py": b"next"}),
    )
    opened: list[str] = []
    extract = tarfile.TarFile.extractfile

    def track(tar: tarfile.TarFile, member: tarfile.TarInfo) -> Any:
        """Record which archive members the scanner actually opens."""
        opened.append(member.name.rsplit("/", 1)[-1])
        return extract(tar, member)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", track)
    sent = {"repos": [{"repo_source_id": SECOND}, SELECTOR]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, boards.calls, connected.revoked) == (422, [], 2)
    assert opened == ["tool.py", "x.py"]


@pytest.mark.parametrize("selection", [SELECTOR, {"repo_source_id": SOURCE}])
@pytest.mark.parametrize("earlier", [False, True])
async def test_generation_rejects_duplicate_selection_before_scanning(
    boards: Boards, connected: _GitHub, selection: dict[str, str], earlier: bool
) -> None:
    """A role, note or empty root folder cannot distinguish a repeated selection."""
    repeated = {**selection, "role": "template", "notes": "second"}
    repeated.setdefault("folder", "")
    prefix = [{"repo_source_id": SECOND}] if earlier else []
    sent = {"repos": [*prefix, selection, repeated]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.revoked, boards.calls) == (422, 0, [])
    assert boards.store.log == []


async def test_generation_pins_interleaved_folders_once(
    boards: Boards, connected: _GitHub
) -> None:
    """Read one branch tip for sibling folders and preserve the caller's order."""
    connected.routes[_ARCHIVE] = (
        200,
        _archive(
            {"app/main.py": b"pass", "cli/run.py": b"run()", "docs/info.txt": b"text"}
        ),
    )
    sent = {
        "repos": [
            SELECTOR,
            {"repo_source_id": SECOND},
            {**SELECTOR, "folder": "cli", "role": "template", "notes": "tools"},
            {**SELECTOR, "folder": "docs"},
        ]
    }
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.archives, connected.revoked) == (200, 1, 2)
    (call,) = boards.calls
    repos = json.loads(call.content)["repos"]
    assert [repo["files"] for repo in repos] == [
        {"main.py": "pass"},
        {"tool.py": "pass"},
        {"run.py": "run()"},
        {},
    ]
    assert [repo["commit_sha"] for repo in repos] == [_SHA, "b" * 40, _SHA, _SHA]
    assert (repos[2]["role"], repos[2]["notes"]) == ("template", "tools")


@pytest.mark.parametrize(
    ("files", "chars", "status"), [(2, 14, 200), (1, 14, 422), (2, 13, 422)]
)
async def test_overlapping_folders_charge_each_copy(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    files: int,
    chars: int,
    status: int,
) -> None:
    """Count app/x.py and x.py separately even though the archive stores one file."""
    monkeypatch.setattr(refinement_repo_scan, "_MAX_FILES", files)
    monkeypatch.setattr(refinement_repo_scan, "_MAX_CHARS", chars)
    connected.routes[_ARCHIVE] = (200, _archive({"app/x.py": "é".encode()}))
    sent = {"repos": [SELECTOR, {**SELECTOR, "folder": ""}]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.archives, connected.revoked) == (status, 1, 1)
    if status == 200:
        (call,) = boards.calls
        assert [repo["files"] for repo in json.loads(call.content)["repos"]] == [
            {"x.py": "é"},
            {"app/x.py": "é"},
        ]
    else:
        assert not boards.calls


@pytest.mark.parametrize(("extra", "status"), [(0, 200), (-1, 422)])
@pytest.mark.parametrize(("ref", "archives"), [("topic/ui", 1), ("main", 2)])
async def test_generation_shares_expansion_across_folders(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    extra: int,
    status: int,
    ref: str,
    archives: int,
) -> None:
    """Count the full archives, including skipped paths, through the exact boundary."""
    data = _archive(
        {"app/main.py": b"pass", "cli/run.py": b"pass", "docs/image.png": bytes(12000)}
    )
    connected.routes[_ARCHIVE] = (200, data)
    connected.routes["/repos/owner/repo/git/ref/heads/main"] = (
        200,
        {"object": {"sha": "a" * 40}},
    )
    connected.routes["/repos/owner/repo/tarball/" + "a" * 40] = (200, data)
    monkeypatch.setattr(
        harness_package, "MAX_UNPACKED", archives * len(gzip.decompress(data)) + extra
    )
    monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 0)
    sent = {"repos": [SELECTOR, {**SELECTOR, "ref": ref, "folder": "cli"}]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.archives, connected.revoked) == (
        status,
        archives,
        1,
    )
    if status == 200:
        (call,) = boards.calls
        assert [repo["files"] for repo in json.loads(call.content)["repos"]] == [
            {"main.py": "pass"},
            {"run.py": "pass"},
        ]
    else:
        assert not boards.calls
        assert not any(entry.startswith("notify") for entry in boards.store.log)

    monkeypatch.setattr(harness_package, "MAX_UNPACKED", len(gzip.decompress(data)))
    assert (await boards.ask("POST", SCAN, SELECTOR)).status_code == 200


@pytest.mark.parametrize(
    ("path", "limit", "status", "scans"),
    [
        (SCAN, 1, 422, 0),
        (SCAN, 6, 422, 1),
        (SCAN, 7, 200, 1),
        (GENERATE, 4, 422, 0),
        (GENERATE, 20, 422, 2),
        (GENERATE, 21, 200, 2),
    ],
)
async def test_notes_share_the_scan_character_budget(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    limit: int,
    status: int,
    scans: int,
) -> None:
    """Reserve notes before GitHub and count characters alongside paths and text."""
    monkeypatch.setattr(refinement_repo_scan, "_MAX_CHARS", limit)
    connected.routes[_ARCHIVE] = (200, _archive({"app/x.py": "é".encode()}))
    first = {**SELECTOR, "notes": "éé"}
    second = {"repo_source_id": SECOND, "notes": "abc"}
    generation = {"repos": [first, second]}
    sent = first if path == SCAN else generation
    answer = await boards.ask("POST", path, sent)
    assert (answer.status_code, connected.revoked) == (status, scans)
    if status == 200:
        (call,) = boards.calls
        body = json.loads(call.content)
        repos = [body] if path == SCAN else body["repos"]
        assert [repo["notes"] for repo in repos] == ["éé", "abc"][:scans]
    else:
        assert not boards.calls
        assert not any(entry.startswith("notify") for entry in boards.store.log)
        if not scans:
            assert boards.store.log == []


@pytest.mark.parametrize(("pairs", "status"), [(20, 200), (21, 422)])
async def test_generation_limits_source_ref_pairs_before_lookup(
    boards: Boards, connected: _GitHub, pairs: int, status: int
) -> None:
    """Count each source and requested ref once, including the default selection."""
    selections = [
        {"repo_source_id": SECOND},
        {"repo_source_id": SOURCE},
        {**SELECTOR, "ref": "main"},
    ]
    for i in range(pairs - len(selections)):
        ref = f"release-{i}"
        connected.routes[f"/repos/owner/repo/git/ref/heads/{ref}"] = (
            200,
            {"object": {"sha": _SHA}},
        )
        selections.append({**SELECTOR, "ref": ref})
    connected.routes[_ARCHIVE] = (
        200,
        _archive(
            {
                "app/main.py": b"pass",
                **{f"src{i}/file.py": b"pass" for i in range(100 - pairs)},
            }
        ),
    )
    selections.extend(
        {**SELECTOR, "ref": "main", "folder": f"src{i}"} for i in range(100 - pairs)
    )
    answer = await boards.ask("POST", GENERATE, {"repos": selections})
    assert answer.status_code == status
    if status == 422:
        assert boards.store.log == boards.calls == []
        assert connected.archives == connected.revoked == 0
    else:
        (call,) = boards.calls
        assert len(json.loads(call.content)["repos"]) == 100
        assert (
            boards.store.log.count("read"),
            connected.archives,
            connected.revoked,
        ) == (2, 1, 2)


async def test_generation_reuses_branch_tips_and_archives(
    boards: Boards, connected: _GitHub
) -> None:
    """Aliases and the live default share reads while preserving each shelf identity."""
    requests: list[str] = []

    async def record(request: httpx.Request) -> None:
        """Count requests handled by the GitHub transport."""
        requests.append(request.url.path)

    connected.client.event_hooks["request"].append(record)
    revision = "a" * 40
    connected.routes["/repos/owner/repo/git/ref/heads/release"] = (
        200,
        {"object": {"sha": revision}},
    )
    connected.routes[f"/repos/owner/repo/tarball/{revision}"] = (
        200,
        _archive({"app/main.py": b"release"}),
    )
    selections = [
        {"repo_source_id": SOURCE, "folder": "app"},
        {**SELECTOR, "ref": "release"},
        SELECTOR,
        {**SELECTOR, "ref": "main"},
    ]
    answer = await boards.ask("POST", GENERATE, {"repos": selections})
    assert answer.status_code == 200
    (call,) = boards.calls
    repos = json.loads(call.content)["repos"]
    assert [(r["logical_path"], r["commit_sha"], r["files"]) for r in repos] == [
        (f"{SOURCE}/default/app", _SHA, {"main.py": PRIVATE}),
        (f"{SOURCE}/branch/release/app", revision, {"main.py": "release"}),
        (f"{SOURCE}/branch/topic%2Fui/app", _SHA, {"main.py": PRIVATE}),
        (f"{SOURCE}/branch/main/app", _SHA, {"main.py": PRIVATE}),
    ]
    assert (boards.store.log.count("read"), connected.revoked, connected.archives) == (
        1,
        1,
        2,
    )
    assert requests.count(_ACCESS) == 1
    assert sum(path.endswith("/access_tokens") for path in requests) == 1
    assert sorted(
        path.split("/heads/")[1] for path in requests if "/heads/" in path
    ) == ["main", "release", "topic/ui"]


@pytest.mark.parametrize(
    ("files", "chars", "status"), [(2, 10, 200), (1, 10, 422), (2, 9, 422)]
)
async def test_generation_charges_each_alias_copy(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    files: int,
    chars: int,
    status: int,
) -> None:
    """Two aliases of one folder spend the file and text allowance twice."""
    monkeypatch.setattr(refinement_repo_scan, "_MAX_FILES", files)
    monkeypatch.setattr(refinement_repo_scan, "_MAX_CHARS", chars)
    connected.routes[_ARCHIVE] = (200, _archive({"app/x.py": "é".encode()}))
    sent = {"repos": [SELECTOR, {**SELECTOR, "ref": "main"}]}
    answer = await boards.ask("POST", GENERATE, sent)
    assert (answer.status_code, connected.archives, connected.revoked) == (status, 1, 1)
    if status == 200:
        (call,) = boards.calls
        assert [r["files"] for r in json.loads(call.content)["repos"]] == [
            {"x.py": "é"}
        ] * 2
    else:
        assert not boards.calls


@pytest.mark.parametrize(
    ("path", "body"), [(SCAN, SELECTOR), (GENERATE, {"repos": [SELECTOR]})]
)
async def test_omits_deployment_keys_from_trees(
    boards: Boards, connected: _GitHub, path: str, body: dict[str, Any]
) -> None:
    """Filter both paths and file contents using the app's configured prefix."""
    boards.services.settings.identity.api_key_prefix = "acme-sk-"
    synthetic = "acme-sk-0123456789ab." + "x" * 32
    connected.routes[_ARCHIVE] = (
        200,
        _archive(
            {
                "app/main.py": b"pass",
                "app/settings.py": f"key = '{synthetic}'".encode(),
                f"app/{synthetic}.py": b"pass",
            }
        ),
    )
    answer = await boards.ask("POST", path, body)
    assert answer.status_code == 200
    (call,) = boards.calls
    payload = json.loads(call.content)
    tree = payload if path == SCAN else payload["repos"][0]
    assert tree["files"] == {"main.py": "pass"}


async def test_public_shelf_without_an_app(boards: Boards, public_github: dict) -> None:
    """Branch and folder selections survive an anonymous public scan."""
    boards.answer = _ok
    source = {"public_repo": "org/project", "folder": "cli", "ref": "topic/ui"}
    answer = await boards.ask("POST", SCAN, source)
    assert answer.status_code == 200
    (call,) = boards.calls
    assert json.loads(call.content) == {
        "repo_name": "Org/Project",
        "source_id": "github-public-42",
        "logical_path": "github-public-42/branch/topic%2Fui/cli",
        "commit_sha": _SHA,
        "files": {"main.py": "pass"},
        "notes": "",
    }


@pytest.mark.parametrize(
    ("status", "headers", "expected", "delay"),
    [
        (429, {}, 429, None),
        (
            403,
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000090"},
            429,
            "90",
        ),
        (403, {"x-ratelimit-remaining": "25", "retry-after": "60"}, 429, "60"),
        (429, {"retry-after": PRIVATE}, 429, None),
        (403, {"x-ratelimit-remaining": "25"}, 502, None),
        (503, {"retry-after": "60"}, 502, None),
    ],
)
async def test_public_github_throttling(
    boards: Boards, monkeypatch: pytest.MonkeyPatch, status, headers, expected, delay
) -> None:
    """Give public scans a safe retry hint only for a GitHub rate limit."""

    async def refuse(_transport: object, request: httpx.Request) -> httpx.Response:
        """Simulate GitHub refusing the public metadata lookup."""
        return httpx.Response(status, headers=headers, text=PRIVATE)

    monkeypatch.setattr("time.time", lambda: 1_800_000_000)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    answer = await boards.ask("POST", SCAN, {"public_repo": "org/project"})
    assert answer.status_code == expected
    assert not boards.calls and PRIVATE not in answer.text
    assert answer.headers.get("retry-after") == delay
    if expected == 429:
        detail = answer.json()["detail"]
        assert "repo_source_id" in detail and "rate limit" in detail
        assert (f"in {delay} seconds" if delay else "later") in detail


async def test_public_and_connected_generation(
    boards: Boards, connected: _GitHub, public_github: dict
) -> None:
    """Group equivalent public names while preserving order around private trees."""
    repos = [
        {"public_repo": "Org/Project", "folder": "cli"},
        SELECTOR,
        {"public_repo": "https://github.com/org/project/", "folder": "app"},
    ]
    answer = await boards.ask("POST", GENERATE, {"repos": repos})
    assert answer.status_code == 200
    (call,) = boards.calls
    trees = json.loads(call.content)["repos"]
    assert [(item["source_id"], item["files"]) for item in trees] == [
        ("github-public-42", {"main.py": "pass"}),
        (SOURCE, {"main.py": PRIVATE}),
        ("github-public-42", {".env.dev.example": "SERVICE_TOKEN=changeme\n"}),
    ]
    assert connected.revoked == 1


@pytest.mark.parametrize(
    "override",
    [
        {"private": True},
        {"visibility": "internal"},
        {"full_name": "other/project"},
        {"id": True},
    ],
)
async def test_public_identity_required(
    boards: Boards, public_github: dict, override: dict
) -> None:
    """A public selector cannot follow a different repository or private metadata."""
    public_github.update(override)
    answer = await boards.ask("POST", SCAN, {"public_repo": "org/project"})
    assert answer.status_code == 409
    assert not boards.calls


@pytest.mark.parametrize(
    "selector",
    [
        {},
        {**SELECTOR, "public_repo": "org/project"},
        {"public_repo": "http://github.com/org/project"},
        {"public_repo": "https://github.com@elsewhere.test/org/project"},
        {"public_repo": "org/.."},
        {"public_repo": "org/project?x"},
        {"public_repo": "org/project/tree/main"},
        {"public_repo": "org/%2Fproject"},
    ],
)
async def test_scan_requires_one_github_identifier(
    boards: Boards, connected: _GitHub, public_github: dict, selector: dict
) -> None:
    """Malformed or ambiguous selections cannot start a repository read."""
    answer = await boards.ask("POST", SCAN, selector)
    assert answer.status_code == 422
    assert not boards.calls and not boards.store.log


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("folder", "folder was not found"),
        ("scope", "invalid repository folder"),
        ("ref", "invalid repository branch"),
        ("tip", "branch metadata"),
        ("tar", "archive is invalid"),
        ("expansion", "archive is too large"),
        ("files", "file or text limit"),
    ],
)
async def test_scan_diagnostics(
    boards: Boards,
    connected: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    reason: str,
) -> None:
    """Separate invalid selections, metadata and archive failures before delivery."""
    selection = SELECTOR.copy()
    if failure == "folder":
        selection["folder"] = "App"
    elif failure == "scope":
        selection["folder"] = "../app"
    elif failure == "ref":
        selection["ref"] = "/main"
    elif failure == "tip":
        connected.routes["/repos/owner/repo/git/ref/heads/topic/ui"] = (
            200,
            {"object": {"sha": PRIVATE}},
        )
    elif failure == "tar":
        connected.routes[_ARCHIVE] = (200, PRIVATE.encode())
    elif failure == "expansion":
        monkeypatch.setattr(harness_package, "MAX_UNPACKED", 1)
        monkeypatch.setattr(harness_package, "MAX_METADATA_BYTES", 0)
    else:
        monkeypatch.setattr(refinement_repo_scan, "_MAX_FILES", 0)
    answer = await boards.ask("POST", SCAN, selection)
    assert answer.status_code == 422 and not boards.calls
    assert reason in answer.json()["detail"].lower()
    assert PRIVATE not in answer.text


def test_bare_repository_name_preserves_git_suffix() -> None:
    """Keep a literal owner/repo distinct from a clone URL naming another repo."""
    request = refinement_edd.GenerateBoard.model_validate(
        {
            "repos": [
                {"public_repo": "Org/Project.git", "folder": "app"},
                {"public_repo": "https://github.com/Org/Project.git", "folder": "cli"},
            ]
        }
    )
    assert [repo.source for repo in request.repos] == ["org/project.git", "org/project"]
