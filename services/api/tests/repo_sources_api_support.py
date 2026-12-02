"""Repo sources (stage 1, 2026-10-09): connecting GitHub repositories through the
platform's GitHub App, against bodies recorded from GitHub."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ge_api.testing import as_user
from ge_core.github_app import GithubApp, GithubAppConfig

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
INSTALLATION = 169715718
OLLAMA = 747019986
FIXTURES = (
    Path(__file__).parents[3] / "packages/ge-core/tests/fixtures/github-app-2026-10-09"
)
VALID_MANIFEST = b"""schema = 1
[generate]
command = ["python", "build.py"]
output = "build/tasks"
[pipeline]
digest_command = ["python", "digest.py"]
"""


def recorded(name: str) -> dict:
    """One recorded GitHub body."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


PERMISSION = "GET /repos/davidbzyk/Ollama/collaborators/davidbzyk/permission"
#: GitHub's recursive tree at the recorded head, in the 2026-10-10 recording's shape.
TREE_ROUTE = f"GET /repos/davidbzyk/Ollama/git/trees/{recorded('commit_head')['sha']}"
TREE = json.loads(
    (FIXTURES.parent / "github-app-2026-10-10/git_tree_folder.json").read_text()
)


def tree_with(*paths: str) -> dict:
    """The recorded tree with a blob at each of *paths*, listed as GitHub lists one."""
    blob = next(entry for entry in TREE["tree"] if entry["type"] == "blob")
    return {**TREE, "tree": TREE["tree"] + [{**blob, "path": p} for p in paths]}


def github_app(overrides: dict | None = None) -> GithubApp:
    """A GitHub App whose transport replays the recorded flow, *overrides* winning."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    routes = {
        "POST /login/oauth/access_token": (200, recorded("oauth_access_token")),
        "GET /user": (200, recorded("user")),
        "GET /user/installations": (200, recorded("user_installations")),
        f"GET /user/installations/{INSTALLATION}/repositories?page=1": (
            200,
            recorded("user_installation_repositories_page1"),
        ),
        f"GET /user/installations/{INSTALLATION}/repositories?page=2": (
            200,
            recorded("user_installation_repositories_page2"),
        ),
        "DELETE /applications/Iv23liTEST/token": (204, {}),
        f"POST /app/installations/{INSTALLATION}/access_tokens": (
            201,
            recorded("installation_access_token"),
        ),
        f"GET /repositories/{OLLAMA}": (200, recorded("repository")),
        "GET /user/130847618": (200, recorded("user_by_id")),
        PERMISSION: (200, recorded("collaborator_permission_admin")),
        "GET /repos/davidbzyk/Ollama/commits/main": (200, recorded("commit_head")),
        "GET /repos/davidbzyk/Ollama/contents/se.toml": (
            404,
            recorded("contents_not_found"),
        ),
        # GitHub answers 404 for the older name too, which a set with no se.toml reads.
        "GET /repos/davidbzyk/Ollama/contents/ge.toml": (
            404,
            recorded("contents_not_found"),
        ),
        TREE_ROUTE: (200, TREE),
    } | (overrides or {})

    def answer(request: httpx.Request) -> httpx.Response:
        """The recorded response for this request, 500 for anything unplanned."""
        page = request.url.params.get("page")
        route = f"{request.method} {request.url.path}"
        status, body = routes.get(
            f"{route}?page={page}" if page else route, routes.get(route, (500, {}))
        )
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    config = GithubAppConfig(
        app_id=5254801,
        slug="ge-dev-test",
        private_key=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
        client_id="Iv23liTEST",
        client_secret="secret",
    )
    return GithubApp(config, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


@pytest.fixture
def github(api_app):
    """Install the replaying GitHub App on the app under test."""
    api_app.state.github_app = github_app()
    return api_app


async def _state(client, user: str = OWNER) -> str:
    """The `state` the start URLs carry for *user*."""
    start = (
        await client.get("/repo-sources/github/start", headers=as_user(user))
    ).json()
    return start["authorize_url"].split("state=", 1)[1]




async def _connect(client, state: str | None = None) -> httpx.Response:
    """Run the post-install connect step as the owner."""
    return await client.post(
        "/repo-sources/github/connect",
        json={
            "code": "code",
            "state": state if state is not None else await _state(client),
        },
        headers=as_user(OWNER),
    )


async def _add(
    client, repo_id: int = OLLAMA, user: str = OWNER, **extra: str
) -> httpx.Response:
    """Connect the Ollama repository."""
    return await client.post(
        "/repo-sources",
        json={"installation_id": INSTALLATION, "github_repo_id": repo_id, **extra},
        headers=as_user(user),
    )




def _added(response: httpx.Response) -> dict[str, bool]:
    """Each listed repository's name and whether the connect marked it added."""
    [installation] = response.json()["installations"]
    return {repo["full_name"]: repo["added"] for repo in installation["repositories"]}












async def _manifest(client, source_id: str) -> dict:
    """The source's manifest read as its owner."""
    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )
    assert read.status_code == 200, read.text
    return read.json()




















RENAMED = {
    **recorded("repository"),
    "full_name": "davidbzyk/ollama-v2",
    "default_branch": "trunk",
}








































