"""The GitHub App client against bodies recorded from GitHub on 2026-10-09."""

import json
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ge_core.github_app import (
    GithubApp,
    GithubAppConfig,
    GithubAuthorizationFailed,
    GithubFileMissing,
    GithubInstallationGone,
    app_jwt,
)

FIXTURES = Path(__file__).parent / "fixtures" / "github-app-2026-10-09"
INSTALLATION = 169715718
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CONFIG = GithubAppConfig(
    app_id=5254801,
    slug="ge-dev-test",
    private_key=KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode(),
    client_id="Iv23liTEST",
    client_secret="secret",
)


def recorded(name: str) -> dict:
    """One recorded GitHub body."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def github(routes: dict, seen: list[httpx.Request]) -> GithubApp:
    """A client whose transport answers each `METHOD path[?page=N]` from *routes*."""

    def answer(request: httpx.Request) -> httpx.Response:
        """The recorded response for this request, 500 for anything unplanned."""
        seen.append(request)
        page = request.url.params.get("page")
        key = f"{request.method} {request.url.path}" + (f"?page={page}" if page else "")
        status, body = routes.get(key, routes.get(key.split("?")[0], (500, {})))
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    return GithubApp(CONFIG, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def test_the_app_jwt_is_rs256_issued_by_the_app_and_short_lived() -> None:
    """GitHub accepts an App JWT for at most ten minutes."""
    token = app_jwt(CONFIG, now=1_000_000)

    claims = jwt.decode(
        token, KEY.public_key(), algorithms=["RS256"], options={"verify_exp": False}
    )
    assert claims == {"iat": 999_940, "exp": 1_000_540, "iss": "5254801"}


USER_FLOW = {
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
}


async def test_user_installations_list_every_page_and_revoke_the_user_token() -> None:
    """GitHub returned 85 repositories 30 at a time; every page is read."""
    seen: list[httpx.Request] = []

    connection = await github(USER_FLOW, seen).user_installations("code")
    [(installation, repositories)] = connection.installations

    assert connection.user_id == 130847618

    assert (installation.installation_id, installation.account_login) == (
        INSTALLATION,
        "davidbzyk",
    )
    assert installation.account_type == "User"
    assert [repo.full_name for repo in repositories] == [
        "davidbzyk/Ollama",
        "davidbzyk/py-trading-bot",
        "davidbzyk/evaluation-guidebook",
    ]
    revoke = seen[-1]
    assert (revoke.method, revoke.url.path) == (
        "DELETE",
        "/applications/Iv23liTEST/token",
    )
    assert revoke.headers["Authorization"].startswith("Basic ")
    # The recorded body is scrubbed, so the revoke carries that same placeholder.
    assert json.loads(revoke.content) == {
        "access_token": recorded("oauth_access_token")["access_token"]
    }


async def test_a_bad_code_is_refused_though_github_answers_200() -> None:
    """GitHub answers a bad or expired code with 200 and an `error` field."""
    routes = {"POST /login/oauth/access_token": (200, recorded("oauth_bad_code"))}

    with pytest.raises(GithubAuthorizationFailed, match="incorrect or expired"):
        await github(routes, []).user_installations("bad")


async def test_a_user_without_the_app_installed_has_no_installations() -> None:
    """Signing in before installing lists nothing, and still revokes the token."""
    seen: list[httpx.Request] = []
    routes = USER_FLOW | {
        "GET /user/installations": (200, {"total_count": 0, "installations": []})
    }

    assert (await github(routes, seen).user_installations("code")).installations == []
    assert seen[-1].method == "DELETE"


async def test_a_token_is_scoped_to_one_repository_and_read_only() -> None:
    """Each use mints its own token for one repository's contents."""
    seen: list[httpx.Request] = []
    routes = {
        f"POST /app/installations/{INSTALLATION}/access_tokens": (
            201,
            recorded("installation_access_token"),
        )
    }

    await github(routes, seen).installation_token(INSTALLATION, 747019986)

    assert json.loads(seen[0].content) == {
        "repository_ids": [747019986],
        "permissions": {"contents": "read", "metadata": "read"},
    }
    assert seen[0].headers["Authorization"].startswith("Bearer ey")


async def test_a_removed_installation_reads_as_gone() -> None:
    """GitHub answers 404 when the App was uninstalled."""
    routes = {
        "POST /app/installations/1/access_tokens": (
            404,
            recorded("installation_not_found"),
        )
    }

    with pytest.raises(GithubInstallationGone):
        await github(routes, []).installation_token(1, 747019986)


async def test_a_file_reads_whole_and_a_missing_or_oversized_one_is_refused() -> None:
    """The manifest read: present, absent (404) or past its cap."""
    path = "GET /repos/davidbzyk/Ollama/contents/ge.toml"
    present = github({path: (200, b"schema = 1\n")}, [])
    absent = github({path: (404, recorded("contents_not_found"))}, [])

    assert await present.read_file("t", "davidbzyk/Ollama", "ge.toml", "main", 100) == (
        b"schema = 1\n"
    )
    with pytest.raises(ValueError, match="over 4 bytes"):
        await present.read_file("t", "davidbzyk/Ollama", "ge.toml", "main", 4)
    with pytest.raises(GithubFileMissing):
        await absent.read_file("t", "davidbzyk/Ollama", "ge.toml", "main", 100)


def test_an_install_state_holds_for_its_user_until_it_expires() -> None:
    """The state binds the round trip through GitHub to one user for fifteen minutes."""
    from ge_core.github_app import (
        authorize_url,
        check_install_state,
        install_state,
        install_url,
    )

    state = install_state(CONFIG, "dev-a", now=1_000_000)

    assert authorize_url(CONFIG, state).endswith(f"client_id=Iv23liTEST&state={state}")
    assert install_url(CONFIG, state).endswith(
        f"/ge-dev-test/installations/new?state={state}"
    )
    check_install_state(CONFIG, "dev-a", state, now=1_000_000 + 899)
    with pytest.raises(GithubAuthorizationFailed, match="from this account"):
        check_install_state(CONFIG, "dev-b", state, now=1_000_000)
    with pytest.raises(GithubAuthorizationFailed, match="expired"):
        check_install_state(CONFIG, "dev-a", state, now=1_000_000 + 901)


def test_a_malformed_state_is_refused_not_crashed() -> None:
    """Non-ASCII digits and text must read as a refusal, never a 500."""
    from ge_core.github_app import check_install_state

    for state in ("\u00b2.x", "1.\u00e9", "", "abc"):
        with pytest.raises(GithubAuthorizationFailed):
            check_install_state(CONFIG, "dev-a", state, now=0)


async def test_a_repository_outside_the_installation_is_unavailable() -> None:
    """GitHub answers 422 when the token asks for a repository it does not reach."""
    from ge_core.github_app import GithubRepositoryUnavailable

    routes = {
        f"POST /app/installations/{INSTALLATION}/access_tokens": (
            422,
            recorded("token_repository_not_accessible"),
        )
    }

    with pytest.raises(GithubRepositoryUnavailable):
        await github(routes, []).installation_token(INSTALLATION, 1)


async def test_an_unknown_ref_reads_as_missing_and_a_repository_reads_by_id() -> None:
    """A typo'd ref is the caller's fault, not GitHub's; repositories read by id."""
    app = github(
        {
            "GET /repos/davidbzyk/Ollama/commits/nope": (
                422,
                recorded("commit_unknown_ref"),
            ),
            "GET /repositories/747019986": (200, recorded("repository")),
        },
        [],
    )

    with pytest.raises(GithubFileMissing, match="no commit at nope"):
        await app.head_commit("t", "davidbzyk/Ollama", "nope")
    assert (await app.repository("t", 747019986)).full_name == "davidbzyk/Ollama"


def test_the_config_never_prints_its_secrets() -> None:
    """A log line or assertion diff that formats the config must not leak the key."""
    assert "PRIVATE KEY" not in repr(CONFIG)
    assert "secret" not in repr(CONFIG)


async def test_refs_and_paths_are_percent_encoded_into_the_url() -> None:
    """A branch name with `/`, `#` or `?` must reach GitHub whole, not as a fragment."""
    seen: list[httpx.Request] = []
    app = github(
        {
            # The fake transport keys routes by the decoded path.
            "GET /repos/davidbzyk/Ollama/commits/feat/a#b?c": (
                200,
                recorded("commit_head"),
            )
        },
        seen,
    )

    await app.head_commit("t", "davidbzyk/Ollama", "feat/a#b?c")

    assert seen[-1].url.raw_path == b"/repos/davidbzyk/Ollama/commits/feat%2Fa%23b%3Fc"


@pytest.mark.parametrize(
    ("answer", "allowed"),
    [
        ((200, recorded("collaborator_permission_admin")), True),
        ((200, recorded("collaborator_permission_none")), False),
        ((404, recorded("collaborator_permission_unknown_login")), False),
    ],
)
async def test_can_read_asks_github_for_the_users_permission_now(
    answer, allowed
) -> None:
    """`none`, or a login GitHub no longer knows, is no access."""
    routes = {
        "GET /user/130847618": (200, recorded("user_by_id")),
        "GET /repos/davidbzyk/Ollama/collaborators/davidbzyk/permission": answer,
    }

    assert (
        await github(routes, []).can_read("t", "davidbzyk/Ollama", 130847618) is allowed
    )


async def test_can_read_follows_the_id_not_a_login_someone_else_may_now_hold() -> None:
    """A renamed account is checked under its new login; a deleted id is no access."""
    renamed = {**recorded("user_by_id"), "login": "davidbzyk-renamed"}
    routes = {
        "GET /user/130847618": (200, renamed),
        "GET /repos/davidbzyk/Ollama/collaborators/davidbzyk-renamed/permission": (
            200,
            recorded("collaborator_permission_admin"),
        ),
        "GET /user/9999999999": (404, recorded("user_by_unknown_id")),
    }
    app = github(routes, [])

    assert await app.can_read("t", "davidbzyk/Ollama", 130847618) is True
    assert await app.can_read("t", "davidbzyk/Ollama", 9999999999) is False
