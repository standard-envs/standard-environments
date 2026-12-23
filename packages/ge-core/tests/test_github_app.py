"""The GitHub App client against bodies recorded from GitHub on 2026-10-09."""

import asyncio
import base64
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
    GithubBranchExists,
    GithubFileMissing,
    GithubInstallationGone,
    GithubNotFastForward,
    GithubPermissionsNotApproved,
    GithubRepositoryUnavailable,
    GithubWriteRefused,
    OneCallApp,
    app_jwt,
    check_pull_state,
    pull_state,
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
    path = "GET /repos/davidbzyk/Ollama/contents/se.toml"
    present = github({path: (200, b"schema = 1\n")}, [])
    absent = github({path: (404, recorded("contents_not_found"))}, [])

    assert await present.read_file("t", "davidbzyk/Ollama", "se.toml", "main", 100) == (
        b"schema = 1\n"
    )
    with pytest.raises(ValueError, match="over 4 bytes"):
        await present.read_file("t", "davidbzyk/Ollama", "se.toml", "main", 4)
    with pytest.raises(GithubFileMissing):
        await absent.read_file("t", "davidbzyk/Ollama", "se.toml", "main", 100)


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
    # A deployment names its own callback; GitHub accepts only a registered one.
    back = "http://localhost:3011/github/callback"
    assert authorize_url(CONFIG, state, back).endswith(
        f"state={state}&redirect_uri=http%3A%2F%2Flocalhost%3A3011%2Fgithub%2Fcallback"
    )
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


MINT = f"POST /app/installations/{INSTALLATION}/access_tokens"
HELD = f"GET /app/installations/{INSTALLATION}"


def installed(**changed: str | None) -> dict:
    """The recorded installation with *changed* permissions; None drops one."""
    [row] = recorded("user_installations")["installations"]
    held = {**row["permissions"], **changed}
    return {**row, "permissions": {k: v for k, v in held.items() if v is not None}}


async def test_a_write_token_names_one_repository_and_only_the_write_permissions() -> (
    None
):
    """Leaving out the repository would reach every one the installation covers."""
    seen: list[httpx.Request] = []
    minted = {**recorded("installation_access_token"), "token": "ghs_write"}

    write = await github({MINT: (201, minted)}, seen).write_token(
        INSTALLATION, 747019986
    )

    assert write.token == "ghs_write"
    assert [json.loads(request.content) for request in seen] == [
        {
            "repository_ids": [747019986],
            "permissions": {
                "contents": "write",
                "pull_requests": "write",
                "metadata": "read",
            },
        }
    ]
    assert "ghs_write" not in f"{write} {write!r}"


@pytest.mark.parametrize(
    "held",
    [
        {"contents": "read"},
        {"pull_requests": None},
        {"contents": "read", "pull_requests": "read"},
    ],
)
async def test_an_installation_without_the_write_permissions_says_where_to_approve(
    held,
) -> None:
    """GitHub answers the same 422 as for a repository it does not reach, so the
    installation's own permissions decide. The 422 wording is from public reports."""
    refused = {"message": "The permissions requested are not granted.", "status": "422"}
    app = github({MINT: (422, refused), HELD: (200, installed(**held))}, [])

    with pytest.raises(GithubPermissionsNotApproved) as caught:
        await app.write_token(INSTALLATION, 747019986)

    assert "davidbzyk" in str(caught.value)
    assert "https://github.com/settings/installations/169715718" in str(caught.value)


async def test_a_write_token_for_a_second_repository_is_unavailable() -> None:
    """With both permissions held, the 422 is about the repository."""
    refused = (422, recorded("token_repository_not_accessible"))
    app = github({MINT: refused, HELD: (200, installed())}, [])

    with pytest.raises(GithubRepositoryUnavailable):
        await app.write_token(INSTALLATION, 1)


async def test_an_installation_removed_after_the_refusal_reads_as_gone() -> None:
    """The App can be uninstalled between the 422 and the look at its permissions."""
    refused = (422, recorded("token_repository_not_accessible"))
    gone = (404, recorded("installation_not_found"))

    with pytest.raises(GithubInstallationGone):
        await github({MINT: refused, HELD: gone}, []).write_token(INSTALLATION, 1)


async def test_a_refused_read_token_never_asks_about_write_permissions() -> None:
    """A read caller keeps its error on an installation that approved no writes."""
    seen: list[httpx.Request] = []
    refused = (422, recorded("token_repository_not_accessible"))
    app = github({MINT: refused, HELD: (200, installed(contents="read"))}, seen)

    with pytest.raises(GithubRepositoryUnavailable):
        await app.installation_token(INSTALLATION, 1)
    assert [request.method for request in seen] == ["POST"]


async def test_a_pulls_token_reads_one_repository_and_its_pull_requests() -> None:
    """Nothing it holds can write."""
    seen: list[httpx.Request] = []
    minted = (201, recorded("installation_access_token"))

    await github({MINT: minted}, seen).pulls_token(INSTALLATION, 747019986)

    assert [json.loads(request.content) for request in seen] == [
        {
            "repository_ids": [747019986],
            "permissions": {
                "contents": "read",
                "metadata": "read",
                "pull_requests": "read",
            },
        }
    ]


async def test_an_installation_without_pull_requests_says_where_to_look() -> None:
    """The refusal names the permission the installation lacks."""
    refused = (422, recorded("token_repository_not_accessible"))
    lacking = (200, installed(pull_requests=None))

    with pytest.raises(GithubPermissionsNotApproved) as caught:
        await github({MINT: refused, HELD: lacking}, []).pulls_token(INSTALLATION, 1)

    assert "davidbzyk" in str(caught.value)
    assert "Pull requests: read" in str(caught.value)
    assert "https://github.com/settings/installations/169715718" in str(caught.value)


@pytest.mark.parametrize("held", ["read", "write"])
async def test_a_pulls_token_refused_with_the_permission_held_is_unavailable(
    held,
) -> None:
    """Holding write includes reading, so the 422 is about the repository."""
    refused = (422, recorded("token_repository_not_accessible"))
    app = github({MINT: refused, HELD: (200, installed(pull_requests=held))}, [])

    with pytest.raises(GithubRepositoryUnavailable):
        await app.pulls_token(INSTALLATION, 1)


@pytest.mark.parametrize(
    "answers",
    [
        {MINT: (404, recorded("installation_not_found"))},
        {
            MINT: (422, recorded("token_repository_not_accessible")),
            HELD: (404, recorded("installation_not_found")),
        },
    ],
    ids=["before the token is asked for", "between the refusal and the look"],
)
async def test_a_pulls_token_for_a_removed_installation_reads_as_gone(answers) -> None:
    """The App can be uninstalled after the plain read token was made."""
    with pytest.raises(GithubInstallationGone):
        await github(answers, []).pulls_token(INSTALLATION, 1)


@pytest.mark.parametrize(
    ("permission", "allowed"),
    [("admin", True), ("write", True), ("read", False), ("none", False)],
)
async def test_can_write_takes_write_or_admin(permission, allowed) -> None:
    """Someone who may only read a repository may not have the App write there."""
    answer = {**recorded("collaborator_permission_admin"), "permission": permission}
    routes = {
        "GET /user/130847618": (200, recorded("user_by_id")),
        "GET /repos/davidbzyk/Ollama/collaborators/davidbzyk/permission": (200, answer),
    }

    app = github(routes, [])

    assert await app.can_write("t", "davidbzyk/Ollama", 130847618) is allowed


async def test_can_write_refuses_a_login_github_no_longer_knows() -> None:
    """A deleted account, or one no longer on the repository, may not write."""
    unknown = (404, recorded("collaborator_permission_unknown_login"))
    routes = {
        "GET /user/130847618": (200, recorded("user_by_id")),
        "GET /repos/davidbzyk/Ollama/collaborators/davidbzyk/permission": unknown,
        "GET /user/9999999999": (404, recorded("user_by_unknown_id")),
    }
    app = github(routes, [])

    assert await app.can_write("t", "davidbzyk/Ollama", 130847618) is False
    assert await app.can_write("t", "davidbzyk/Ollama", 9999999999) is False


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


#: The 2026-10-11 probe: a branch, two commits and a draft pull request on
#: code_review_private, then closed and deleted.
WRITES = Path(__file__).parent / "fixtures" / "github-app-2026-10-11"
REPO = "davidbzyk/code_review_private"
GIT = f"/repos/{REPO}/git"
BENCHMARK = "6d0c1a52-3f9e-4c47-9a40-6f0f6b1f2a11"


def probed(name: str) -> dict:
    """One body recorded by the 2026-10-11 pull-request probe."""
    return json.loads((WRITES / f"{name}.json").read_text())


def test_a_pull_state_names_its_benchmark_and_only_its_user_completes_it() -> None:
    """The state binds the user and the benchmark; another user, a changed benchmark
    or an expired state is refused."""
    state = pull_state(CONFIG, "dev-contributor", BENCHMARK, now=1_000)
    assert state.startswith(f"pr.{BENCHMARK}.")
    assert check_pull_state(CONFIG, "dev-contributor", state, now=1_000) == BENCHMARK
    other = BENCHMARK.replace("6d0c", "7e1d")
    for user, forged, now in (
        ("dev-stranger", state, 1_000),
        ("dev-contributor", state.replace(BENCHMARK, other), 1_000),
        ("dev-contributor", state, 1_000 + 16 * 60),
        ("dev-contributor", "1.abc", 1_000),
    ):
        with pytest.raises(GithubAuthorizationFailed):
            check_pull_state(CONFIG, user, forged, now=now)


SESSION = {
    "POST /login/oauth/access_token": (200, recorded("oauth_access_token")),
    "GET /user": (200, recorded("user")),
    "DELETE /applications/Iv23liTEST/token": (204, {}),
}


async def test_a_user_session_revokes_its_token_even_when_the_work_fails() -> None:
    """The token lives for the block only: it is revoked on success and on error."""
    seen: list[httpx.Request] = []
    app = github(SESSION, seen)
    async with app.user_session("code") as user:
        assert user.user_id == recorded("user")["id"]
        token = user.token
    with pytest.raises(RuntimeError):
        async with app.user_session("code"):
            raise RuntimeError("push failed")
    revokes = [r for r in seen if r.method == "DELETE"]
    assert len(revokes) == 2
    assert json.loads(revokes[0].content) == {"access_token": token}


async def test_an_installation_token_is_ended_with_itself() -> None:
    """GitHub ends the token that signs the call; one it does not end raises."""
    seen: list[httpx.Request] = []
    route = "DELETE /installation/token"
    await github({route: (204, {})}, seen).revoke_installation_token("ghs_made")
    (sent,) = seen
    assert sent.headers["Authorization"] == "Bearer ghs_made"
    with pytest.raises(httpx.HTTPStatusError):
        await github({route: (500, {})}, seen).revoke_installation_token("ghs_made")


async def test_an_ending_that_was_cancelled_is_asked_for_again() -> None:
    """The request may never have reached GitHub, so its token still counts as made."""
    mint = f"POST /app/installations/{INSTALLATION}/access_tokens"
    app = OneCallApp(github({mint: (201, {"token": "ghs_made"})}, []), "a test")
    await app.installation_token(INSTALLATION, 1)
    waiting, ended = asyncio.Event(), []

    async def end(token: str) -> None:
        """GitHub says nothing the first time."""
        if not waiting.is_set():
            waiting.set()
            await asyncio.Event().wait()
        ended.append(token)

    app.revoke_installation_token = end
    first = asyncio.create_task(app.end())
    await asyncio.wait_for(waiting.wait(), 1)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    await app.end()
    await app.end()
    assert ended == ["ghs_made"]


async def _chunks(*parts: bytes):
    """*parts* as an async stream, the way the CAS hands a file over."""
    for part in parts:
        yield part


async def test_a_commit_is_written_blob_tree_commit_branch_then_pull() -> None:
    """Each write sends GitHub's shape and returns the sha or pull GitHub answered."""
    seen: list[httpx.Request] = []
    app = github(
        {
            f"POST {GIT}/blobs": (201, probed("git_blob_created")),
            f"POST {GIT}/trees": (201, probed("git_tree_created")),
            f"POST {GIT}/commits": (201, probed("git_commit_created")),
            f"POST {GIT}/refs": (201, probed("git_ref_created")),
            f"POST /repos/{REPO}/pulls": (201, probed("pull_created")),
        },
        seen,
    )
    text = b"# ge probe\n" * 1000 + b"tail"
    blob = await app.create_blob(
        "t", REPO, _chunks(text[:7], text[7:4001], text[4001:])
    )
    assert blob == probed("git_blob_created")["sha"]
    sent = json.loads(b"".join([part async for part in seen[0].stream]))
    assert sent["encoding"] == "base64"
    assert base64.b64decode(sent["content"]) == text

    tree = await app.create_tree(
        "t", REPO, "b" * 40, {"ge-probe/README.md": (blob, "100644")}
    )
    assert tree == probed("git_tree_created")["sha"]
    assert json.loads(seen[1].content) == {
        "base_tree": "b" * 40,
        "tree": [
            {
                "path": "ge-probe/README.md",
                "mode": "100644",
                "type": "blob",
                "sha": blob,
            }
        ],
    }
    commit = await app.create_commit("t", REPO, "Edit prompts", tree, "c" * 40)
    assert commit == probed("git_commit_created")["sha"]
    assert json.loads(seen[2].content) == {
        "message": "Edit prompts",
        "tree": tree,
        "parents": ["c" * 40],
    }
    await app.create_branch("t", REPO, "ge/prompts/x", commit)
    assert json.loads(seen[3].content) == {
        "ref": "refs/heads/ge/prompts/x",
        "sha": commit,
    }
    pull = await app.open_pull("t", REPO, "ge/prompts/x", "main", "Title", "Body")
    assert (pull.number, pull.url, pull.state) == (
        4,
        "https://github.com/davidbzyk/code_review_private/pull/4",
        "open",
    )


async def test_reads_of_a_branch_commit_and_pull_answer_as_recorded() -> None:
    """A missing branch reads None; a commit gives its tree; a closed pull says so."""
    commit = probed("git_commit")
    app = github(
        {
            f"GET {GIT}/ref/heads/main": (200, probed("git_ref")),
            f"GET {GIT}/ref/heads/gone": (404, probed("git_ref_not_found")),
            f"GET {GIT}/commits/{commit['sha']}": (200, commit),
            f"GET /repos/{REPO}/pulls/4": (200, probed("pull_closed")),
        },
        [],
    )
    assert (
        await app.branch_head("t", REPO, "main") == probed("git_ref")["object"]["sha"]
    )
    assert await app.branch_head("t", REPO, "gone") is None
    assert await app.commit_tree("t", REPO, commit["sha"]) == commit["tree"]["sha"]
    pull = await app.pull("t", REPO, 4)
    assert (pull.state, pull.merged) == ("closed", False)


async def test_moving_a_branch_only_fast_forwards() -> None:
    """GitHub's 422 "not a fast forward" is raised as such; nothing forces."""
    seen: list[httpx.Request] = []
    app = github(
        {
            f"PATCH {GIT}/refs/heads/ge/prompts/x": (
                422,
                probed("git_ref_not_fast_forward"),
            )
        },
        seen,
    )
    with pytest.raises(GithubNotFastForward):
        await app.move_branch("t", REPO, "ge/prompts/x", "d" * 40)
    assert json.loads(seen[0].content) == {"sha": "d" * 40, "force": False}


async def test_an_existing_branch_and_a_refused_write_are_named() -> None:
    """A taken branch name, and a 403 or 404 on a write, raise their own errors."""
    app = github(
        {
            f"POST {GIT}/refs": (422, probed("git_ref_exists")),
            f"POST {GIT}/blobs": (
                403,
                {"message": "Resource not accessible by integration"},
            ),
            f"POST {GIT}/trees": (404, {"message": "Not Found"}),
        },
        [],
    )
    with pytest.raises(GithubBranchExists):
        await app.create_branch("t", REPO, "ge/prompts/x", "d" * 40)
    with pytest.raises(
        GithubWriteRefused, match="cannot write to davidbzyk/code_review"
    ):
        await app.create_blob("t", REPO, _chunks(b"x"))
    with pytest.raises(GithubWriteRefused):
        await app.create_tree("t", REPO, "b" * 40, {"a.md": ("e" * 40, "100644")})


async def test_commit_archive_follows_redirect_without_forwarding_credentials():
    """Private archives stream from GitHub's signed redirect without the token."""
    seen = []

    def answer(request):
        """Return a signed archive redirect and its source bytes."""
        seen.append(request)
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer fixture"
            return httpx.Response(
                302,
                headers={
                    "Location": "https://codeload.github.com/example/source/legacy.tar.gz/abc?token=signed"
                },
            )
        assert "authorization" not in request.headers
        return httpx.Response(200, content=b"archive")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        app = GithubApp(CONFIG, client)
        chunks = app.archive("fixture", "example/source", "a" * 40)
        assert b"".join([chunk async for chunk in chunks]) == b"archive"
    assert len(seen) == 2
