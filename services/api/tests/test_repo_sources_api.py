"""Repo sources (stage 1, 2026-10-09): connecting GitHub repositories through the
platform's GitHub App, against bodies recorded from GitHub."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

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


def github_app(overrides: dict | None = None) -> GithubApp:
    """A GitHub App whose transport replays the recorded flow, *overrides* winning."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    routes = {
        "POST /login/oauth/access_token": (200, recorded("oauth_access_token")),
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
        "GET /repos/davidbzyk/Ollama": (200, recorded("repository")),
        "GET /repos/davidbzyk/Ollama/commits/main": (200, recorded("commit_head")),
        "GET /repos/davidbzyk/Ollama/contents/ge.toml": (
            404,
            recorded("contents_not_found"),
        ),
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


async def _add(client, repo_id: int = OLLAMA, user: str = OWNER) -> httpx.Response:
    """Connect the Ollama repository."""
    return await client.post(
        "/repo-sources",
        json={
            "installation_id": INSTALLATION,
            "github_repo_id": repo_id,
            "full_name": "davidbzyk/Ollama",
        },
        headers=as_user(user),
    )


async def test_connect_lists_the_repositories_the_user_reaches(
    client, session, users, github
) -> None:
    """Every page of the user's repositories is listed and recorded on the grant."""
    await session.commit()

    connected = await _connect(client)

    assert connected.status_code == 200, connected.text
    [body] = connected.json()["installations"]
    assert (body["installation_id"], body["account_login"]) == (
        INSTALLATION,
        "davidbzyk",
    )
    assert [repo["full_name"] for repo in body["repositories"]] == [
        "davidbzyk/Ollama",
        "davidbzyk/py-trading-bot",
        "davidbzyk/evaluation-guidebook",
    ]


async def test_a_bad_install_code_is_refused(client, session, users, api_app) -> None:
    """GitHub answers a bad code with 200 and an error; the API answers 403."""
    await session.commit()
    api_app.state.github_app = github_app(
        {"POST /login/oauth/access_token": (200, recorded("oauth_bad_code"))}
    )

    refused = await _connect(client)

    assert refused.status_code == 403, refused.text
    assert "incorrect or expired" in refused.json()["detail"]


async def test_a_repository_needs_the_callers_own_grant(
    client, session, users, github
) -> None:
    """Before connecting, or for a repository GitHub did not list, adding is refused."""
    await session.commit()

    before = await _add(client)
    await _connect(client)
    unlisted = await _add(client, repo_id=12345)
    stranger = await _add(client, user=STRANGER)

    assert before.status_code == 403, before.text
    assert unlisted.status_code == 403, unlisted.text
    assert stranger.status_code == 403, stranger.text


async def test_a_connected_repository_is_read_only_by_its_owner(
    client, session, users, github
) -> None:
    """Owner reads and lists it, privately; a stranger gets 404; delete forgets it."""
    await session.commit()
    await _connect(client)

    created = await _add(client)
    source_id = created.json()["source_id"]
    again = await _add(client)
    mine = await client.get("/repo-sources", headers=as_user(OWNER))
    theirs = await client.get(f"/repo-sources/{source_id}", headers=as_user(STRANGER))
    removed = await client.delete(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    after = await client.get("/repo-sources", headers=as_user(OWNER))

    assert created.status_code == 201, created.text
    assert created.json()["default_branch"] == "main"
    assert again.json()["source_id"] == source_id
    assert [row["full_name"] for row in mine.json()] == ["davidbzyk/Ollama"]
    assert mine.headers["cache-control"] == "private, no-store"
    assert theirs.status_code == 404
    assert removed.status_code == 204
    assert after.json() == []


@pytest.mark.parametrize(
    ("contents", "status", "reason"),
    [
        ((404, recorded("contents_not_found")), "missing", "ge.toml is not in"),
        ((200, b"schema = 2\n"), "invalid", "schema"),
        ((200, VALID_MANIFEST), "found", None),
    ],
)
async def test_the_manifest_reads_at_the_default_branch_head(
    client, session, users, api_app, contents, status, reason
) -> None:
    """Missing, invalid with its reason, or found and parsed, at a named commit."""
    await session.commit()
    api_app.state.github_app = github_app(
        {"GET /repos/davidbzyk/Ollama/contents/ge.toml": contents}
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    body = read.json()
    assert body["status"] == status
    assert body["commit"] == recorded("commit_head")["sha"]
    assert (reason is None) == (body["reason"] is None)
    if reason:
        assert reason in body["reason"]
    if status == "found":
        assert body["manifest"]["generate"]["output"] == "build/tasks"


async def test_a_removed_installation_reads_as_disconnected(
    client, session, users, api_app
) -> None:
    """GitHub answers 404 for a removed installation; the source says so."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]
    api_app.state.github_app = github_app(
        {
            f"POST /app/installations/{INSTALLATION}/access_tokens": (
                404,
                recorded("installation_not_found"),
            )
        }
    )

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.json()["status"] == "disconnected"


async def test_connect_needs_the_state_the_callers_own_install_url_carried(
    client, session, users, github
) -> None:
    """A crafted callback link must not attach someone else's installation."""
    await session.commit()

    forged = await _connect(client, state="forged")
    strangers = await _connect(client, state=await _state(client, STRANGER))

    assert forged.status_code == 403, forged.text
    assert strangers.status_code == 403, strangers.text


async def test_an_old_grant_cannot_add_a_repository(
    client, session, users, github
) -> None:
    """Access recorded at connect may have been revoked since, so it expires."""
    from ge_api.db.tables import GithubInstallationGrant

    await session.commit()
    await _connect(client)
    grant = await session.get(GithubInstallationGrant, (OWNER, INSTALLATION))
    assert grant is not None
    grant.verified_at = grant.verified_at - timedelta(hours=2)
    await session.commit()

    refused = await _add(client)

    assert refused.status_code == 403, refused.text
    assert "connect GitHub again" in refused.json()["detail"]
