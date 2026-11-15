"""Repo sources (stage 1, 2026-10-09): connecting GitHub repositories through the
platform's GitHub App, against bodies recorded from GitHub."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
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


async def test_github_start_returns_to_the_callers_own_callback(
    client, users, github
) -> None:
    """The sign-in names the page's own callback, so 3000, 3011 and production each
    return to themselves; anything but an http(s) `/github/callback` is refused."""
    back = "http://localhost:3011/github/callback"
    start = await client.get(
        "/repo-sources/github/start", params={"callback": back}, headers=as_user(OWNER)
    )
    assert start.status_code == 200, start.text
    assert parse_qs(urlparse(start.json()["authorize_url"]).query)["redirect_uri"] == [
        back
    ]
    for bad in ("javascript:alert(1)", "http://localhost:3011/elsewhere"):
        refused = await client.get(
            "/repo-sources/github/start",
            params={"callback": bad},
            headers=as_user(OWNER),
        )
        assert refused.status_code == 422, bad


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


def _added(response: httpx.Response) -> dict[str, bool]:
    """Each listed repository's name and whether the connect marked it added."""
    [installation] = response.json()["installations"]
    return {repo["full_name"]: repo["added"] for repo in installation["repositories"]}


async def test_connect_marks_what_the_last_connect_did_not_list(
    client, session, users, api_app
) -> None:
    """A first connect marks every repository added; a reconnect marks only those the
    caller's previous grant for that installation did not list."""
    await session.commit()
    page1 = recorded("user_installation_repositories_page1")
    only_ollama = {**page1, "total_count": 1, "repositories": page1["repositories"][:1]}
    api_app.state.github_app = github_app(
        {
            f"GET /user/installations/{INSTALLATION}/repositories?page=1": (
                200,
                only_ollama,
            )
        }
    )
    first = await _connect(client)
    api_app.state.github_app = github_app()
    second = await _connect(client)

    assert _added(first) == {"davidbzyk/Ollama": True}
    assert _added(second) == {
        "davidbzyk/Ollama": False,
        "davidbzyk/py-trading-bot": True,
        "davidbzyk/evaluation-guidebook": True,
    }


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
    their_list = await client.get("/repo-sources", headers=as_user(STRANGER))
    removed = await client.delete(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    after = await client.get("/repo-sources", headers=as_user(OWNER))

    assert created.status_code == 201, created.text
    assert their_list.json() == []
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
        ((404, recorded("contents_not_found")), "missing", "no se.toml"),
        ((200, b"schema = 2\n"), "invalid", "schema"),
        ((200, VALID_MANIFEST), "found", None),
    ],
)
async def test_the_manifest_reads_at_the_default_branch_head(
    client, session, users, api_app, contents, status, reason
) -> None:
    """Missing, invalid with its reason, or found and parsed, at a named commit."""
    await session.commit()
    # GitHub's tree lists a committed root se.toml, as it lists every file.
    tree = tree_with("se.toml") if contents[0] == 200 else TREE
    api_app.state.github_app = github_app(
        {
            "GET /repos/davidbzyk/Ollama/contents/se.toml": contents,
            TREE_ROUTE: (200, tree),
        }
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


async def _manifest(client, source_id: str) -> dict:
    """The source's manifest read as its owner."""
    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )
    assert read.status_code == 200, read.text
    return read.json()


async def test_a_source_with_no_root_manifest_reads_the_one_in_its_tree(
    client, session, users, api_app
) -> None:
    """A monorepo's one `se.toml` is found and read, so no path has to be set."""
    await session.commit()
    nested = "packages/plugins/code-review/se.toml"
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with(nested, "README.md.se.toml")),
            f"GET /repos/davidbzyk/Ollama/contents/{nested}": (200, VALID_MANIFEST),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert (body["status"], body["path"]) == ("found", nested)
    assert body["manifest"]["generate"]["output"] == "build/tasks"


async def test_several_manifests_in_the_tree_are_each_an_eval_set(
    client, session, users, api_app
) -> None:
    """Every se.toml is a set, each read alone, so one invalid file spoils no other."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("a/se.toml", "b/se.toml")),
            "GET /repos/davidbzyk/Ollama/contents/a/se.toml": (200, VALID_MANIFEST),
            "GET /repos/davidbzyk/Ollama/contents/b/se.toml": (200, b"schema = 2\n"),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert (body["status"], body["path"]) == ("found", None)
    assert [(s["path"], s["status"]) for s in body["sets"]] == [
        ("a/se.toml", "found"),
        ("b/se.toml", "invalid"),
    ]
    assert body["sets"][0]["manifest"]["generate"]["output"] == "build/tasks"


async def test_discovery_lists_only_set_paths_an_import_can_name(
    client, session, users, api_app
) -> None:
    """Review (PR 945): a `se.toml` path the import and link routes refuse (a `..`, or
    over the columns' 255 characters) is not listed as a set."""
    await session.commit()
    long_path = "x" * 250 + "/se.toml"
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("ok/se.toml", "a..b/se.toml", long_path)),
            "GET /repos/davidbzyk/Ollama/contents/ok/se.toml": (200, b"schema = 2\n"),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert [item["path"] for item in body["sets"]] == ["ok/se.toml"]


async def test_several_sets_none_usable_read_as_the_first_ones_status(
    client, session, users, api_app
) -> None:
    """Review (eval sets): the top-level status says found only when some set is; else
    it carries the first set's status and reason, as a one-set read would."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("a/se.toml", "b/se.toml")),
            "GET /repos/davidbzyk/Ollama/contents/a/se.toml": (200, b"schema = 2\n"),
            "GET /repos/davidbzyk/Ollama/contents/b/se.toml": (200, b"schema = 2\n"),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert body["status"] == "invalid"
    assert body["reason"] == body["sets"][0]["reason"]
    assert (body["path"], body["manifest"]) == (None, None)


async def test_a_truncated_tree_finds_no_manifest(
    client, session, users, api_app
) -> None:
    """Review: GitHub truncating a huge tree reads as missing, never as an error."""
    await session.commit()
    truncated = {**tree_with("deep/se.toml"), "truncated": True}
    api_app.state.github_app = github_app({TREE_ROUTE: (200, truncated)})
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    # Only the root is read, so the one set is `evals/` under the default path.
    assert (body["status"], body["path"]) == ("missing", "se.toml")
    assert [s["path"] for s in body["sets"]] == ["se.toml"]


async def test_a_named_manifest_path_is_never_searched_for(
    client, session, users, api_app
) -> None:
    """A path the owner set is read as named; a missing one stays missing."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("other/se.toml")),
            "GET /repos/davidbzyk/Ollama/contents/config/se.toml": (
                404,
                recorded("contents_not_found"),
            ),
            "GET /repos/davidbzyk/Ollama/contents/config/ge.toml": (
                404,
                recorded("contents_not_found"),
            ),
            "GET /repos/davidbzyk/Ollama/contents/other/se.toml": (200, VALID_MANIFEST),
        }
    )
    await _connect(client)
    source_id = (await _add(client, manifest_path="config/se.toml")).json()["source_id"]

    body = await _manifest(client, source_id)

    # Its one set is the named file; the tree's other se.toml is not a set of it.
    assert body["status"] == "missing"
    assert [s["path"] for s in body["sets"]] == ["config/se.toml"]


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


RENAMED = {
    **recorded("repository"),
    "full_name": "davidbzyk/ollama-v2",
    "default_branch": "trunk",
}


async def test_a_reconnect_drops_grants_github_no_longer_lists(
    client, session, users, api_app
) -> None:
    """An installation the user lost on GitHub stops granting adds after a reconnect."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    api_app.state.github_app = github_app(
        {"GET /user/installations": (200, {"total_count": 0, "installations": []})}
    )
    await _connect(client)

    refused = await _add(client)

    assert refused.status_code == 403, refused.text


async def test_adding_again_refreshes_a_renamed_repository(
    client, session, users, api_app
) -> None:
    """Sources are keyed by GitHub's id; a second add updates name and branch."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    first = (await _add(client)).json()
    api_app.state.github_app = github_app(
        {
            f"GET /repositories/{OLLAMA}": (200, RENAMED),
            "GET /repos/davidbzyk/ollama-v2/collaborators/davidbzyk/permission": (
                200,
                recorded("collaborator_permission_admin"),
            ),
        }
    )

    again = await _add(client)

    assert again.status_code == 201, again.text
    assert again.json()["source_id"] == first["source_id"]
    assert (again.json()["full_name"], again.json()["default_branch"]) == (
        "davidbzyk/ollama-v2",
        "trunk",
    )


async def test_a_manifest_read_follows_a_rename_on_github(
    client, session, users, api_app
) -> None:
    """A rename or new default branch is picked up on read, not a 502 forever."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]
    api_app.state.github_app = github_app(
        {
            f"GET /repositories/{OLLAMA}": (200, RENAMED),
            "GET /repos/davidbzyk/ollama-v2/collaborators/davidbzyk/permission": (
                200,
                recorded("collaborator_permission_admin"),
            ),
            "GET /repos/davidbzyk/ollama-v2/commits/trunk": (
                200,
                recorded("commit_head"),
            ),
            "GET /repos/davidbzyk/ollama-v2/contents/se.toml": (200, VALID_MANIFEST),
            TREE_ROUTE.replace("Ollama", "ollama-v2"): (200, tree_with("se.toml")),
        }
    )

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )
    stored = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))

    assert read.json()["status"] == "found", read.text
    assert stored.json()["full_name"] == "davidbzyk/ollama-v2"


async def test_an_unknown_ref_reads_as_missing(client, session, users, api_app) -> None:
    """GitHub answers 422 for a ref with no commit; that is the caller's, not a 502."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            "GET /repos/davidbzyk/Ollama/commits/nope": (
                422,
                recorded("commit_unknown_ref"),
            )
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    read = await client.get(
        f"/repo-sources/{source_id}/manifest?ref=nope", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    assert (read.json()["status"], read.json()["commit"]) == ("missing", None)
    assert "no commit at nope" in read.json()["reason"]


@pytest.mark.parametrize(
    ("route", "answer", "expected"),
    [
        (
            f"POST /app/installations/{INSTALLATION}/access_tokens",
            (422, recorded("token_repository_not_accessible")),
            403,
        ),
        (
            f"POST /app/installations/{INSTALLATION}/access_tokens",
            (404, recorded("installation_not_found")),
            409,
        ),
        (f"GET /repositories/{OLLAMA}", (503, {}), 502),
    ],
)
async def test_github_failures_on_add_map_to_a_reason(
    client, session, users, api_app, route, answer, expected
) -> None:
    """A repository the installation no longer reaches, the App removed, GitHub down."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    api_app.state.github_app = github_app({route: answer})

    added = await _add(client)

    assert added.status_code == expected, added.text


async def test_github_down_on_connect_is_a_502(client, session, users, api_app) -> None:
    """GitHub erroring is retryable, not the API's own failure."""
    await session.commit()
    api_app.state.github_app = github_app({"GET /user/installations": (503, {})})

    connected = await _connect(client)

    assert connected.status_code == 502, connected.text
    assert connected.json()["detail"] == "GitHub answered 503"


async def test_an_admin_reads_and_removes_any_source(
    client, session, users, github
) -> None:
    """Owner or admin, as the overlay routes; anyone else gets 404 (tested above)."""
    await session.commit()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    read = await client.get(f"/repo-sources/{source_id}", headers=as_user("dev-admin"))
    removed = await client.delete(
        f"/repo-sources/{source_id}", headers=as_user("dev-admin")
    )

    assert read.status_code == 200
    assert removed.status_code == 204


async def test_a_manifest_path_with_dotdot_is_refused_as_bad_input(
    client, session, users, github
) -> None:
    """The request rule and the table CHECK are one rule: a 422, not a 500."""
    await session.commit()
    await _connect(client)

    refused = await _add(client, manifest_path="docs/a..b/se.toml")

    assert refused.status_code == 422, refused.text


async def test_adding_again_with_a_new_manifest_path_stores_it(
    client, session, users, github
) -> None:
    """The POST states the path to read; re-adding must not keep the old one."""
    await session.commit()
    await _connect(client)
    first = (await _add(client)).json()

    again = await _add(client, manifest_path="config/se.toml")

    assert again.json()["source_id"] == first["source_id"]
    assert again.json()["manifest_path"] == "config/se.toml"


async def test_a_failed_token_revocation_fails_the_connect(
    client, session, users, api_app
) -> None:
    """The user token must not outlive the check, so a refused revoke is a 502."""
    await session.commit()
    api_app.state.github_app = github_app(
        {"DELETE /applications/Iv23liTEST/token": (500, {})}
    )

    connected = await _connect(client)

    assert connected.status_code == 502, connected.text


async def test_the_source_list_is_bounded(client, session, users, github) -> None:
    """Like the overlay list: newest first, `limit` capped at 200."""
    await session.commit()
    await _connect(client)
    await _add(client)

    one = await client.get("/repo-sources?limit=1", headers=as_user(OWNER))
    too_many = await client.get("/repo-sources?limit=201", headers=as_user(OWNER))

    assert len(one.json()) == 1
    assert too_many.status_code == 422


async def test_the_source_list_finds_one_repository_by_full_name(
    client, session, users
) -> None:
    """`full_name` names one of the caller's sources, ignoring case, however many newer
    ones they keep; another user's source of that name stays theirs (issue 1690)."""
    from ge_api.db.tables import RepoSource

    def source(owner: str, repo_id: int, name: str, day: int) -> RepoSource:
        """A connected repository row, created on *day* of November 2026."""
        return RepoSource(
            owner_id=owner,
            installation_id=INSTALLATION,
            github_repo_id=repo_id,
            full_name=name,
            default_branch="main",
            github_user_id=130847618,
            created_at=datetime(2026, 11, day, tzinfo=UTC),
        )

    session.add_all(
        [
            source(OWNER, 1, "acme/evals", 1),
            source(STRANGER, 2, "acme/evals", 1),
            *(source(OWNER, 10 + n, f"acme/newer-{n}", 2 + n) for n in range(3)),
        ]
    )
    await session.commit()

    newest = await client.get("/repo-sources?limit=1", headers=as_user(OWNER))
    found = await client.get(
        "/repo-sources",
        params={"full_name": "ACME/Evals", "limit": 1},
        headers=as_user(OWNER),
    )
    missing = await client.get(
        "/repo-sources", params={"full_name": "acme/other"}, headers=as_user(OWNER)
    )
    theirs = await client.get(
        "/repo-sources", params={"full_name": "acme/evals"}, headers=as_user(STRANGER)
    )

    assert [row["full_name"] for row in newest.json()] == ["acme/newer-2"]
    assert found.status_code == 200, found.text
    assert [(row["full_name"], row["github_repo_id"]) for row in found.json()] == [
        ("acme/evals", 1)
    ]
    assert missing.status_code == 200 and missing.json() == []
    assert [row["github_repo_id"] for row in theirs.json()] == [2]


async def test_writes_that_return_private_repositories_are_not_cached(
    client, session, users, github
) -> None:
    """Connect and add answer with the caller's repositories, like the reads."""
    await session.commit()

    connected = await _connect(client)
    added = await _add(client)

    for response in (connected, added):
        assert response.headers["cache-control"] == "private, no-store"
        assert "X-Dev-User" in response.headers["vary"]


@pytest.mark.parametrize(
    "answer",
    [
        (200, recorded("collaborator_permission_none")),
        (404, recorded("collaborator_permission_unknown_login")),
    ],
)
async def test_a_user_who_lost_github_access_reads_nothing(
    client, session, users, api_app, answer
) -> None:
    """Removed from the repository or org on GitHub: the manifest is not read."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]
    api_app.state.github_app = github_app({PERMISSION: answer})

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    assert (read.json()["status"], read.json()["manifest"]) == ("no-access", None)
    assert "no longer has access to davidbzyk/Ollama" in read.json()["reason"]


async def test_a_user_without_access_learns_nothing_new_about_the_repository(
    client, session, users, api_app
) -> None:
    """A rename after access was lost is neither stored nor named back to them."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]
    api_app.state.github_app = github_app(
        {
            f"GET /repositories/{OLLAMA}": (200, RENAMED),
            "GET /repos/davidbzyk/ollama-v2/collaborators/davidbzyk/permission": (
                200,
                recorded("collaborator_permission_none"),
            ),
        }
    )

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )
    stored = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))

    assert read.json()["status"] == "no-access"
    assert "ollama-v2" not in read.text
    assert (stored.json()["full_name"], stored.json()["default_branch"]) == (
        "davidbzyk/Ollama",
        "main",
    )


async def test_a_user_removed_after_connecting_cannot_add_the_repository(
    client, session, users, api_app
) -> None:
    """The grant is an hour old at most, but GitHub's answer now decides the add."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    api_app.state.github_app = github_app(
        {
            f"GET /repositories/{OLLAMA}": (200, RENAMED),
            "GET /repos/davidbzyk/ollama-v2/collaborators/davidbzyk/permission": (
                200,
                recorded("collaborator_permission_none"),
            ),
        }
    )

    refused = await _add(client)
    listed = await client.get("/repo-sources", headers=as_user(OWNER))

    assert refused.status_code == 403, refused.text
    assert "ollama-v2" not in refused.text
    assert listed.json() == []


async def test_a_manifest_path_with_a_nul_byte_is_bad_input(
    client, session, users, github
) -> None:
    """Postgres text cannot hold NUL, so the request rule refuses it: 422, not 500."""
    await session.commit()
    await _connect(client)

    refused = await _add(client, manifest_path="ge\x00.toml")

    assert refused.status_code == 422, refused.text


async def test_adding_again_without_a_path_keeps_the_one_stored(
    client, session, users, github
) -> None:
    """The picker sends no path, so it must not reset one set through the API."""
    await session.commit()
    await _connect(client)
    await _add(client, manifest_path="config/se.toml")

    again = await _add(client)

    assert again.json()["manifest_path"] == "config/se.toml"


async def test_a_manifest_read_names_the_repository_as_now_stored(
    client, session, users, api_app
) -> None:
    """After a rename the read says the new name, so the page can refresh its row."""
    await session.commit()
    api_app.state.github_app = github_app()
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]
    api_app.state.github_app = github_app(
        {
            f"GET /repositories/{OLLAMA}": (200, RENAMED),
            "GET /repos/davidbzyk/ollama-v2/collaborators/davidbzyk/permission": (
                200,
                recorded("collaborator_permission_admin"),
            ),
            "GET /repos/davidbzyk/ollama-v2/commits/trunk": (
                200,
                recorded("commit_head"),
            ),
            "GET /repos/davidbzyk/ollama-v2/contents/se.toml": (
                404,
                recorded("contents_not_found"),
            ),
            TREE_ROUTE.replace("/Ollama/", "/ollama-v2/"): (200, TREE),
        }
    )

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert (read.json()["full_name"], read.json()["default_branch"]) == (
        "davidbzyk/ollama-v2",
        "trunk",
    )


async def test_a_folder_still_on_ge_toml_is_listed_under_its_se_toml_path(
    client, session, users, api_app
) -> None:
    """A set whose manifest is still `ge.toml` keeps its `se.toml` key, read from the
    file that is there, so imports and links made under either name still match."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("a/ge.toml", "b/se.toml")),
            "GET /repos/davidbzyk/Ollama/contents/a/ge.toml": (200, VALID_MANIFEST),
            "GET /repos/davidbzyk/Ollama/contents/b/se.toml": (200, VALID_MANIFEST),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert [(s["path"], s["status"]) for s in body["sets"]] == [
        ("a/se.toml", "found"),
        ("b/se.toml", "found"),
    ]


async def test_a_folder_holding_both_manifest_names_reads_se_toml(
    client, session, users, api_app
) -> None:
    """One folder is one set: with `se.toml` and `ge.toml` side by side, `se.toml` is
    the one read, so a half-finished rename never doubles a set."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("a/ge.toml", "a/se.toml")),
            "GET /repos/davidbzyk/Ollama/contents/a/se.toml": (200, VALID_MANIFEST),
            "GET /repos/davidbzyk/Ollama/contents/a/ge.toml": (200, b"schema = 2\n"),
        }
    )
    await _connect(client)
    source_id = (await _add(client)).json()["source_id"]

    body = await _manifest(client, source_id)

    assert [(s["path"], s["status"]) for s in body["sets"]] == [("a/se.toml", "found")]


async def test_a_named_manifest_path_reads_its_older_named_file_until_renamed(
    client, session, users, api_app
) -> None:
    """A source named with `ge.article.toml` is stored under `se.article.toml` and
    reads the older file while the repository still has only that one."""
    await session.commit()
    api_app.state.github_app = github_app(
        {
            TREE_ROUTE: (200, tree_with("config/ge.article.toml")),
            "GET /repos/davidbzyk/Ollama/contents/config/se.article.toml": (
                404,
                recorded("contents_not_found"),
            ),
            "GET /repos/davidbzyk/Ollama/contents/config/ge.article.toml": (
                200,
                VALID_MANIFEST,
            ),
        }
    )
    await _connect(client)
    added = await _add(client, manifest_path="config/ge.article.toml")
    assert added.json()["manifest_path"] == "config/se.article.toml"

    body = await _manifest(client, added.json()["source_id"])

    assert (body["status"], body["path"]) == ("found", "config/se.article.toml")
