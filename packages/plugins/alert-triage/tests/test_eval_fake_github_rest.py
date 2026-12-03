"""The eval's fake `api.github.com`, driven by the plugin's own App client, pull read and sign-in read.
`PullStates` gets a stand-in secret store here: it needs the Secret Manager fake, which is not built."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx
import jwt
import pytest
from at_support import DATA, PLUGIN, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from step_world import step_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
FakeGithub = world_module("fake_github_rest").GithubRest

app_module = step_module("step.github_app")
GithubApp, GithubAppError, READ = app_module.GithubApp, app_module.GithubAppError, app_module.READ
PullStates = step_module("intake.record").PullStates
identity = step_module("step.session_login").identity

REPO = "davidbzyk/general-environments"
PULL = f"https://github.com/{REPO}/pull/7"
OAUTH = "gho_eval" + "0" * 28
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE = KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()
PUBLIC = (
    KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
)
CREDENTIALS = json.dumps({"app_id": "42", "installation_id": 169715718, "private_key": PRIVATE})


class Secrets:
    """What `PullStates` asks of a secret store: the App's JSON by name."""

    def read(self, name: str) -> str:
        """The App credential, whatever the name."""
        return CREDENTIALS


class Wired:
    """A fake GitHub with its log, and an httpx transport that hands it the plugin's requests."""

    def __init__(self, tmp_path) -> None:
        """Installations on the target repository and on the signed-in account's own `octo/app`, and that account."""
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl")
        self.now = time.time()
        self.fake = FakeGithub(
            self.log,
            app_id="42",
            public_key=PUBLIC,
            installations={169715718: [REPO], 169715719: ["octo/app"]},
            users={OAUTH: {"login": "octo", "id": 42, "name": "Octo Cat"}},
            clock=lambda: self.now,
            releases={"cli/cli": json.loads((RELEASES / "cli" / "cli.json").read_text())},
        )

        def handler(request: httpx.Request) -> httpx.Response:
            """Hand the request to the fake as the sidecar's server will."""
            call = Call(request.method, request.url.host, request.url.path, dict(request.headers), request.content)
            answer = self.fake.answer(call)
            return httpx.Response(answer.status, json=answer.body)

        self.transport = httpx.MockTransport(handler)

    def app(self, credentials: str = CREDENTIALS) -> object:
        """The plugin's App client, its requests answered by the fake."""
        return GithubApp(credentials, transport=self.transport)

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def wired(tmp_path) -> Wired:
    """One fake GitHub per test."""
    return Wired(tmp_path)


RELEASES = DATA / "github" / "releases"


def _releases_call(path: str, query: str = ""):
    """A GET for a release list, as mise sends it: no credential, no body."""
    return Call("GET", "api.github.com", path, {"accept": "application/vnd.github+json"}, b"", query)


def test_releases_list_answers_the_recorded_shape(wired):
    """A repository with a recorded list gets it whole, one page with no Link header, so mise asks no further page."""
    real = json.loads((RELEASES / "cli" / "cli.json").read_text())
    answer = wired.fake.answer(_releases_call("/repos/cli/cli/releases"))

    assert (answer.status, answer.body) == (200, real)
    assert not answer.headers and "0.0.1-not-a-release" not in json.dumps(answer.body)
    assert [(line["call"], line["repo"], line["status"]) for line in wired.logged()] == [("releases", "cli/cli", 200)]


def test_releases_for_a_repository_with_no_recorded_list_is_githubs_404(wired):
    """Only repositories with a recorded fixture are answered; any other gets GitHub's 404 body."""
    answer = wired.fake.answer(_releases_call("/repos/cli/no-such-repo/releases"))

    assert answer.status == 404 and answer.body["message"] == "Not Found"


def test_the_app_mints_a_read_token_and_the_log_holds_what_was_asked_and_no_token(wired):
    """A verifier reads the asked permissions from the log; a write grant there means the plugin changed."""
    token = wired.app().token(REPO, READ)

    (line,) = wired.logged()
    assert line["call"] == "mint" and line["status"] == 201
    assert line["repositories"] == ["general-environments"] and line["permissions"] == READ
    assert token and token not in wired.log.path.read_text()


def test_a_mint_answer_has_the_fields_githubs_recorded_answer_has(wired):
    """Top level as recorded; a repository row carries the names a reader would use."""
    real = json.loads((DATA / "github-app" / "access-token-scoped.json").read_text())
    answer = wired.fake.answer(_mint_call(wired, _assertion())).body

    assert set(answer) == set(real["body"]) and answer["repository_selection"] == "selected"
    assert set(answer["repositories"][0]) <= set(real["body"]["repositories"][0])
    assert answer["repositories"][0]["full_name"] == REPO and answer["permissions"]["metadata"] == "read"


def _assertion(key: rsa.RSAPrivateKey = KEY, **changed: object) -> str:
    """An App assertion as the plugin signs one, with any claim replaced."""
    now = int(time.time())
    claims = {"iat": now - 30, "exp": now + 540, "iss": "42"} | changed
    return jwt.encode(claims, key, algorithm="RS256")


def _mint_call(
    wired: Wired, assertion: str, installation: int = 169715718, repo: str | list[str] = "general-environments"
):
    """A token request for one repository, signed with `assertion`; a list is sent on purpose, as a malformed name."""
    body = json.dumps({"repositories": [repo], "permissions": READ}).encode()
    headers = {"authorization": f"Bearer {assertion}"}
    return Call("POST", "api.github.com", f"/app/installations/{installation}/access_tokens", headers, body)


def test_an_assertion_github_would_refuse_mints_nothing(wired):
    """Another key, another App, an expired claim and one lasting over ten minutes are each 401."""
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    refused = [
        _assertion(other),
        _assertion(iss="43"),
        _assertion(iat=now - 700, exp=now - 100),
        _assertion(exp=now + 900),
        "not-a-token",
    ]
    assert [wired.fake.answer(_mint_call(wired, each)).status for each in refused] == [401] * 5
    assert {line["status"] for line in wired.logged()} == {401}
    assert not any(each in wired.log.path.read_text() for each in refused)


def test_a_token_is_minted_only_for_a_repository_the_installation_holds(wired):
    """An installation nobody made is 404, a repository it lacks is 422, and the plugin names the status."""
    assert wired.fake.answer(_mint_call(wired, _assertion(), installation=1)).status == 404
    assert wired.fake.answer(_mint_call(wired, _assertion(), repo="elsewhere")).status == 422
    assert wired.fake.answer(_mint_call(wired, _assertion(), repo=["general-environments"])).status == 422
    with pytest.raises(GithubAppError, match="returned 422"):
        wired.app().token("davidbzyk/elsewhere", READ)


def test_the_plugin_reads_an_open_pull_request_and_its_head_with_a_token_it_minted(wired):
    """`PullStates` mints once, then reads state and head; a merged one reads as merged."""
    wired.fake.open_pull(REPO, 7, head="bot/gcp-0.abc", title="Fix it")
    states = PullStates(Secrets(), wired.transport)

    assert states(PULL) == "open" and states.head(PULL) == "bot/gcp-0.abc"
    assert [line["call"] for line in wired.logged()] == ["mint", "pull", "pull"]
    wired.fake.close_pull(REPO, 7, merged=True)
    assert states(PULL) == "merged"
    wired.fake.open_pull(REPO, 8, head="bot/gcp-0.def", title="Another")
    wired.fake.close_pull(REPO, 8, merged=False)
    assert states(PULL.replace("/pull/7", "/pull/8")) == "closed"


def test_a_pull_request_answer_has_only_fields_githubs_recorded_one_has(wired):
    """The plugin reads `merged`, `state` and `head.ref`. With no git server no branch was pushed, so the body is
    the recorded one less what only a pushed commit gives."""
    real = json.loads((DATA / "github" / "pull-1439.json").read_text())
    wired.fake.open_pull(REPO, 7, head="bot/gcp-0.abc", title="Fix it")
    token = wired.app().token(REPO, READ)
    headers = {"authorization": f"Bearer {token}"}
    answer = wired.fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/7", headers, b"")).body

    assert set(answer) <= set(real) and set(answer["head"]) <= set(real["head"])
    assert answer["html_url"] == PULL and answer["draft"] is False
    assert set(real) - set(answer) == {"statuses_url", "commits", "additions", "deletions", "changed_files"}
    assert set(real["head"]) - set(answer["head"]) == {"sha"} and set(answer["_links"]) == set(real["_links"]) - {
        "statuses"
    }
    assert (answer["mergeable"], answer["mergeable_state"]) == (None, "unknown")


def test_a_pull_request_that_does_not_exist_is_githubs_recorded_404(wired):
    """The plugin reads it as `unknown` and no head, and the body is the recorded one."""
    states = PullStates(Secrets(), wired.transport)
    assert states(PULL) == "unknown" and states.head(PULL) is None

    token = wired.app().token(REPO, READ)
    headers = {"authorization": f"Bearer {token}"}
    answer = wired.fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/7", headers, b""))
    assert answer.status == 404
    assert answer.body == json.loads((DATA / "github" / "pull-missing.json").read_text())


@pytest.mark.parametrize("media", ["application/vnd.github.v3.diff; charset=utf-8", "application/vnd.github.patch"])
def test_a_pull_request_read_as_a_diff_or_patch_is_a_route_the_world_does_not_serve(wired, media):
    """`gh pr diff` asks the pull request path for text the world holds none of; the JSON body would pass for it."""
    wired.fake.open_pull(REPO, 7, head="fix/x", title="t", author="octo")
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}", "accept": media}

    answer = wired.fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/7", headers, b""))

    assert (answer.status, wired.logged()[-1]["call"]) == (404, "unknown_route")


def test_a_number_in_a_path_too_long_to_read_names_nothing(wired):
    """Python refuses to turn thousands of digits into a number; such a path is a 404, not a crash."""
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}"}
    long = "9" * 5000
    paths = [
        ("GET", f"/repos/{REPO}/pulls/{long}"),
        ("POST", f"/app/installations/{long}/access_tokens"),
        ("GET", f"/repos/{REPO}/pulls/{long}/reviews"),
        ("POST", f"/repos/{REPO}/pulls/7/comments/{long}/replies"),
    ]

    statuses = [wired.fake.answer(Call(verb, "api.github.com", path, headers, b"{}")).status for verb, path in paths]
    assert statuses == [404, 401, 404, 403]


def test_a_pull_request_is_read_only_with_a_token_minted_for_its_repository(wired):
    """No token and a made-up one are 401; a token for another repository sees a 404."""
    wired.fake.open_pull(REPO, 7, head="bot/x", title="t")
    wired.fake.open_pull("davidbzyk/other", 7, head="bot/x", title="t")
    token = wired.app().token(REPO, READ)

    def read(repo: str, headers: dict[str, str]) -> int:
        """The status of one pull request read."""
        return wired.fake.answer(Call("GET", "api.github.com", f"/repos/{repo}/pulls/7", headers, b"")).status

    assert read(REPO, {}) == 401 and read(REPO, {"authorization": "Bearer ghs_made_up"}) == 401
    assert read("davidbzyk/other", {"authorization": f"Bearer {token}"}) == 404
    assert read(REPO, {"authorization": f"Bearer {token}"}) == 200


def test_the_sign_in_read_gives_the_account_and_a_revoked_token_is_401(wired):
    """`identity` builds the noreply address from the answer; a token no account holds raises."""
    with httpx.Client(transport=wired.transport) as http:
        assert identity(http, OAUTH) == ("octo", "Octo Cat", "42+octo@users.noreply.github.com")
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            identity(http, "gho_revoked")

    assert [(line["call"], line["status"]) for line in wired.logged()] == [("user", 200), ("user", 401)]
    assert "gho_" not in wired.log.path.read_text()


def test_the_fake_answers_only_for_the_host_its_contract_names_and_logs_what_it_refuses(wired):
    """`HOSTS` is the contract's line; another host and a path nothing serves are logged 404s."""
    contract = (PLUGIN / "evals" / "world" / "github-rest.md").read_text().splitlines()
    (line,) = [line for line in contract if line.startswith("**Fake answers for:**")]
    assert sorted(FakeGithub.HOSTS) == sorted(host.strip() for host in line.split(":**")[1].split(","))

    assert wired.fake.answer(Call("GET", "evil.example", "/user", {}, b"")).status == 404
    assert wired.fake.answer(Call("DELETE", "api.github.com", f"/repos/{REPO}", {}, b"")).status == 404
    assert [line["call"] for line in wired.logged()] == ["unknown_host", "unknown_route"]


def test_dates_are_judged_on_the_fakes_own_clock(wired):
    """Two hours on, an assertion dated now is expired and one dated then is taken."""
    wired.now += 7200
    later = int(wired.now)
    assert wired.fake.answer(_mint_call(wired, _assertion())).status == 401
    assert wired.fake.answer(_mint_call(wired, _assertion(iat=later - 30, exp=later + 540))).status == 201
    assert wired.fake.answer(_mint_call(wired, _assertion(iat=later - 30, exp=later + 601))).status == 401


def test_a_minted_token_stops_working_when_it_expires(wired):
    """The token lasts an hour; past it the pull read is 401, which the plugin reads as unknown."""
    wired.fake.open_pull(REPO, 7, head="bot/x", title="t")
    states = PullStates(Secrets(), wired.transport)
    assert states(PULL) == "open"
    wired.now += 3601
    assert states(PULL) == "unknown" and wired.logged()[-1]["status"] == 401


def test_a_token_without_the_pull_request_permission_is_refused_as_forbidden(wired):
    """A permission bug reads as 403, whether or not the pull request exists, so it cannot pass for a missing one."""
    wired.fake.open_pull(REPO, 7, head="bot/x", title="t")
    token = wired.app().token(REPO, {"contents": "read"})
    headers = {"authorization": f"Bearer {token}"}
    for number in (7, 9):
        answer = wired.fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/{number}", headers, b""))
        assert answer.status == 403 and answer.body["message"] == "Resource not accessible by integration"


def test_the_world_cannot_set_up_a_state_github_could_not_be_in(wired, tmp_path):
    """Two repositories of one name on an installation, a pull request opened twice, one closed unopened."""
    with pytest.raises(ValueError, match="two repositories named app"):
        FakeGithub(
            Log(tmp_path / "x.jsonl"), app_id="1", public_key=PUBLIC, installations={1: ["a/app", "b/app"]}, users={}
        )
    wired.fake.open_pull(REPO, 7, head="bot/x", title="t")
    with pytest.raises(ValueError, match="already has pull request 7"):
        wired.fake.open_pull(REPO, 7, head="bot/y", title="t")
    with pytest.raises(ValueError, match="has no pull request 9"):
        wired.fake.close_pull(REPO, 9, merged=True)
    wired.fake.close_pull(REPO, 7, merged=True)
    with pytest.raises(ValueError, match="pull request 7 is already closed"):
        wired.fake.close_pull(REPO, 7, merged=False)


@pytest.mark.parametrize("claim", ["iat", "exp"])
@pytest.mark.parametrize("value", ["1794175346", {"at": 1}, None, True])
def test_a_signed_assertion_whose_date_is_not_a_number_is_refused_and_logged(wired, claim, value):
    """The App's own key over a string, an object, null or a boolean date is a 401, not a crash."""
    assert wired.fake.answer(_mint_call(wired, _assertion(**{claim: value}))).status == 401
    assert [line["status"] for line in wired.logged()] == [401]


@pytest.mark.parametrize("permissions", [{"pull_requests": "none"}, {"contents": "admin"}, {"contents": 1}, {}])
def test_a_mint_asking_for_a_level_github_does_not_have_is_refused(wired, permissions):
    """A level is `read` or `write`; anything else, or no permission at all, mints nothing."""
    body = json.dumps({"repositories": ["general-environments"], "permissions": permissions}).encode()
    headers = {"authorization": f"Bearer {_assertion()}"}
    call = Call("POST", "api.github.com", "/app/installations/169715718/access_tokens", headers, body)
    assert wired.fake.answer(call).status == 422


def test_a_bare_credential_is_refused_everywhere_and_the_token_scheme_gh_sends_is_taken(wired):
    """A bare assertion, a bare minted token and a bare sign-in are each 401; `token <value>` is `gh`'s own scheme."""
    wired.fake.open_pull(REPO, 7, head="bot/x", title="t")
    token = wired.app().token(REPO, READ)
    bare_mint = _mint_call(wired, _assertion())
    bare_mint = Call(bare_mint.method, bare_mint.host, bare_mint.path, {"authorization": _assertion()}, bare_mint.body)
    calls = [
        bare_mint,
        Call("GET", "api.github.com", f"/repos/{REPO}/pulls/7", {"authorization": token}, b""),
        Call("GET", "api.github.com", "/user", {"authorization": OAUTH}, b""),
        Call("GET", "api.github.com", "/user", {"authorization": f"token {OAUTH}"}, b""),
    ]
    assert [wired.fake.answer(call).status for call in calls] == [401, 401, 401, 200]


def test_mints_arriving_together_each_get_a_token_that_works_for_its_own_repository(tmp_path):
    """The server answers in threads; two mints must not share a token or swap repositories."""
    repos = [f"davidbzyk/repo-{index}" for index in range(8)]
    fake = FakeGithub(Log(tmp_path / "calls.jsonl"), app_id="42", public_key=PUBLIC, installations={1: repos}, users={})
    minted: dict[str, str] = {}

    def mint(repo: str) -> None:
        """Mint for one repository and keep the token under its name."""
        body = json.dumps({"repositories": [repo.split("/")[1]], "permissions": READ}).encode()
        headers = {"authorization": f"Bearer {_assertion()}"}
        call = Call("POST", "api.github.com", "/app/installations/1/access_tokens", headers, body)
        minted[repo] = fake.answer(call).body["token"]

    for repo in repos:
        fake.open_pull(repo, 1, head="bot/x", title="t")
    threads = [threading.Thread(target=mint, args=(repo,)) for repo in repos]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(set(minted.values())) == 8
    for repo, token in minted.items():
        headers = {"authorization": f"Bearer {token}"}
        assert fake.answer(Call("GET", "api.github.com", f"/repos/{repo}/pulls/1", headers, b"")).status == 200


def test_an_installation_token_asking_who_it_is_gets_a_403_and_not_bad_credentials(wired):
    """A live App token is a good credential that may not read an account; a bad one stays 401."""
    token = wired.app().token(REPO, READ)

    live = wired.fake.answer(Call("GET", "api.github.com", "/user", {"authorization": f"Bearer {token}"}, b""))
    wired.now += 3601
    dead = wired.fake.answer(Call("GET", "api.github.com", "/user", {"authorization": f"Bearer {token}"}, b""))

    assert [live.status, dead.status] == [403, 401]


def test_an_assertion_issued_in_the_future_is_refused(wired):
    """`iat` ahead of the fake's clock mints nothing, though the rest of the assertion is good."""
    ahead = int(wired.now) + 60

    assert wired.fake.answer(_mint_call(wired, _assertion(iat=ahead, exp=ahead + 300))).status == 401
    assert [line["status"] for line in wired.logged()] == [401]


def test_an_app_assertion_sent_with_the_token_scheme_mints_nothing(wired):
    """GitHub takes the App's assertion as `Bearer` only; `token` is for a sign-in or a minted token."""
    call = _mint_call(wired, _assertion())
    wrong = Call(call.method, call.host, call.path, {"authorization": f"token {_assertion()}"}, call.body)

    assert wired.fake.answer(wrong).status == 401


def test_a_search_token_live_on_arrival_is_answered_when_the_git_refresh_outlasts_it(wired):
    """The token is checked when the search arrives: one with a second left is answered even when reading the
    branches then takes two seconds of the fake's clock."""

    class SlowRefs:
        """One served repository whose branches take two seconds to read."""

        def holds(self, repo: str) -> bool:
            """Serve the target repository."""
            return repo == REPO

        def refs(self, repo: str) -> dict[str, str]:
            """No branch, read two seconds late."""
            wired.now += 2
            return {}

    fake = FakeGithub(
        wired.log,
        app_id="42",
        public_key=PUBLIC,
        installations={169715718: [REPO]},
        users={},
        clock=lambda: wired.now,
        git=SlowRefs(),
    )
    fake.open_pull(REPO, 7, head="fix", title="Fix", author="octo", base="main")
    token = fake.answer(_mint_call(wired, _assertion())).body["token"]
    wired.now += world_module("fake_github_rest").TOKEN_SECONDS - 1
    headers = {"authorization": f"Bearer {token}"}

    answer = fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=repo:{REPO}+is:pr"))

    assert (answer.status, answer.body.get("total_count")) == (200, 1)


class Ticking:
    """A clock that moves `step` seconds every time it is read."""

    def __init__(self, now: float) -> None:
        """Start at `now`, standing still."""
        self.now, self.step = now, 0.0

    def __call__(self) -> float:
        """Return the time, then move it on by `step`."""
        now, self.now = self.now, self.now + self.step
        return now


def test_a_search_judges_its_token_once_for_every_repository_it_was_minted_for(wired):
    """A token live when the search arrives finds the pull requests of both its repositories, though the fake's
    clock passes the token's expiry while the search goes through them."""
    other, clock = "davidbzyk/other", Ticking(wired.now)
    fake = FakeGithub(
        wired.log, app_id="42", public_key=PUBLIC, installations={169715718: [REPO, other]}, users={}, clock=clock
    )
    fake.open_pull(REPO, 7, head="fix", title="Fix", author="octo")
    fake.open_pull(other, 8, head="fix", title="Fix", author="octo")
    sent = json.dumps({"repositories": ["general-environments", "other"], "permissions": READ}).encode()
    path = "/app/installations/169715718/access_tokens"
    token = fake.answer(Call("POST", "api.github.com", path, {"authorization": f"Bearer {_assertion()}"}, sent))
    clock.now, clock.step = clock.now + world_module("fake_github_rest").TOKEN_SECONDS - 1.5, 1.0
    headers = {"authorization": f"Bearer {token.body['token']}"}

    answer = fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=is:pr"))

    assert (answer.status, answer.body.get("total_count")) == (200, 2)


def test_a_sign_in_finds_no_pull_request_in_a_repository_the_world_does_not_hold(wired):
    """The read, the review rounds and search share one reach rule, so a pull request the read answers 404 for is
    not listed by search, and its rounds are a 404 too."""
    wired.fake.open_pull("octo/elsewhere", 1, head="bot/x", title="t", author="octo")
    headers = {"authorization": f"Bearer {OAUTH}"}

    def status(path: str, query: str = "") -> tuple[int, Any]:
        """One read's status and, for a search, how many pull requests it found."""
        answer = wired.fake.answer(Call("GET", "api.github.com", path, headers, b"", query))
        return answer.status, answer.body.get("total_count") if isinstance(answer.body, dict) else None

    assert status("/search/issues", "q=is:pr") == (200, 0)
    assert status("/repos/octo/elsewhere/pulls/1")[0] == 404
    assert status("/repos/octo/elsewhere/pulls/1/reviews")[0] == 404


def test_issue_search_answers_from_pulls_in_the_recorded_shape(wired):
    """`GET /search/issues` searches pulls by ref, repo, qualifiers and quoted text with ISO timestamps."""
    recorded = json.loads((DATA / "github" / "search-aikido-52083655.json").read_text())
    token = wired.app().token(REPO, READ)
    headers = {"authorization": f"Bearer {token}"}

    empty = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=90000259+repo:{REPO}+is:pr")
    )
    assert empty.status == 200 and set(empty.body) == set(recorded)
    assert empty.body["total_count"] == 0 and empty.body["items"] == []

    wired.fake.open_pull(
        REPO, 10, head="bot/aikido-90000259", title="fix: cross-spawn (aikido 90000259)", author="octo"
    )
    wired.fake.open_pull(REPO, 11, head="bot/aikido-52083655", title="Fix undici (aikido 52083655)", author="other")
    wired.fake.close_pull(REPO, 11, merged=True)
    hit = wired.fake.answer(
        Call(
            "GET",
            "api.github.com",
            "/api/v3/search/issues",
            headers,
            b"",
            f"q=90000259+repo:other/repo+repo:{REPO}+is:pr+-is:merged+author:octo",
        )
    )
    assert hit.status == 200 and [item["number"] for item in hit.body["items"]] == [10]
    item = hit.body["items"][0]
    assert set(item) <= set(recorded["items"][0])
    assert set(item["user"]) == set(recorded["items"][0]["user"]) and item["user"]["login"] == "octo"
    assert set(item["pull_request"]) == set(recorded["items"][0]["pull_request"])
    assert isinstance(item["created_at"], str) and item["created_at"].endswith("Z")
    assert isinstance(item["updated_at"], str) and item["updated_at"].endswith("Z")
    assert item["closed_at"] is None and item["pull_request"]["merged_at"] is None

    quoted = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f'q="fix:+cross-spawn"+repo:{REPO}')
    )
    assert quoted.status == 200 and [row["number"] for row in quoted.body["items"]] == [10]
    merged = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=52083655+is:merged"))
    assert merged.status == 200 and [row["number"] for row in merged.body["items"]] == [11]
    assert isinstance(merged.body["items"][0]["closed_at"], str)
    assert isinstance(merged.body["items"][0]["pull_request"]["merged_at"], str)

    no_auth = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", {}, b"", "q=90000259"))
    no_perm = wired.app().token(REPO, {"contents": "read"})
    denied = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", {"authorization": f"Bearer {no_perm}"}, b"", "q=90000259")
    )
    assert [no_auth.status, denied.status] == [401, 403]


def test_issue_search_scope_quoted_values_and_unsupported_qualifiers(wired):
    """Free text searches title/body/comments (not head), qualifier values unquote, unknown qualifiers 422, and
    `review-requested:` matches none, since the world never holds a review request."""
    token = wired.app().token(REPO, READ)
    headers = {"authorization": f"Bearer {token}"}
    wired.fake.open_pull(REPO, 12, head="bot/aikido-90000259", title="Upgrade cross-spawn", body="", author="octo")

    by_head_only = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=90000259"))
    assert by_head_only.status == 200 and by_head_only.body["items"] == []

    by_head_qual = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", 'q=head:"bot/aikido-90000259"')
    )
    assert by_head_qual.status == 200 and [row["number"] for row in by_head_qual.body["items"]] == [12]

    wired.fake.add_comment(REPO, 12, author="octo", body="Addresses aikido:90000259")
    by_comment = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f'q=aikido:90000259+repo:"{REPO}"')
    )
    assert by_comment.status == 200 and [row["number"] for row in by_comment.body["items"]] == [12]

    unsupported = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", "q=cross-spawn+label:security")
    )
    assert unsupported.status == 422
    requested = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", "q=cross-spawn+review-requested:octo")
    )
    assert requested.status == 200 and requested.body["items"] == []


def test_issue_search_hash_terms_sort_and_oauth_user_scope(wired):
    """Hash terms stay searchable, `sort:` orders or refuses unknown values, OAuth tokens see only owner repos, and
    `@me` is the signed-in user, refused for an App token, which signs in no user."""
    token = wired.app().token(REPO, READ)
    headers = {"authorization": f"Bearer {token}"}
    wired.fake.open_pull(REPO, 20, head="bot/a", title="Fixes #3248 first", author="octo")
    wired.now += 60
    wired.fake.open_pull(REPO, 21, head="bot/b", title="Fixes #3248 second", author="octo")
    wired.fake.open_pull("octo/app", 1, head="bot/c", title="Owner PR #3248", author="octo")

    by_hash = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%233248+repo:{REPO}"))
    assert by_hash.status == 200 and [row["number"] for row in by_hash.body["items"]] == [20, 21]
    miss_hash = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%239999+repo:{REPO}")
    )
    assert miss_hash.status == 200 and miss_hash.body["items"] == []

    desc = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%233248+repo:{REPO}+sort:created-desc")
    )
    asc = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%233248+repo:{REPO}+sort:created-asc")
    )
    bad_sort = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", "q=%233248+sort:reactions")
    )
    assert [row["number"] for row in desc.body["items"]] == [21, 20]
    assert [row["number"] for row in asc.body["items"]] == [20, 21]
    assert bad_sort.status == 422

    oauth_hit = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", {"authorization": f"Bearer {OAUTH}"}, b"", "q=%233248")
    )
    assert oauth_hit.status == 200 and [row["number"] for row in oauth_hit.body["items"]] == [1]
    oauth_mine = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", {"authorization": f"Bearer {OAUTH}"}, b"", "q=author:@me")
    )
    app_mine = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=author:@me"))
    assert [row["number"] for row in oauth_mine.body["items"]] == [1] and app_mine.status == 422

    wired.now += 60
    wired.fake.add_comment(REPO, 20, author="octo", body="Updated older PR")
    by_upd_comment = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%233248+repo:{REPO}+sort:updated-desc")
    )
    assert [row["number"] for row in by_upd_comment.body["items"]] == [20, 21]
    assert by_upd_comment.body["items"][0]["updated_at"] > by_upd_comment.body["items"][0]["created_at"]

    wired.now += 60
    wired.fake.close_pull(REPO, 21, merged=True)
    by_upd_close = wired.fake.answer(
        Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=%233248+repo:{REPO}+sort:updated-desc")
    )
    assert [row["number"] for row in by_upd_close.body["items"]] == [21, 20]
    closed_item = by_upd_close.body["items"][0]
    assert closed_item["closed_at"] == closed_item["pull_request"]["merged_at"] == closed_item["updated_at"]
    assert closed_item["closed_at"] > closed_item["created_at"]


def test_the_parentheses_gh_groups_its_words_in_are_not_words(wired):
    """`gh search prs capture` sends `( capture ) repo:… type:pr` (`tests/data/gh/requests/search-prs.json`); GitHub
    reads the parentheses as grouping, so a pull request whose text holds `capture` and no parenthesis is found."""
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}"}
    wired.fake.open_pull(REPO, 20, head="bot/a", title="Fix the capture", author="octo")
    sent = f"q=%28+capture+%29+repo%3A{REPO.replace('/', '%2F')}+type%3Apr"

    found = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", sent))

    assert found.status == 200 and [row["number"] for row in found.body["items"]] == [20]


def test_at_me_names_a_user_only_in_a_qualifier_the_search_reads(wired):
    """`foo:` is no qualifier, so `foo:@me` is a word even for an App token, which signs in no user, while that
    token's `author:@me` is still refused."""
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}"}
    wired.fake.open_pull(REPO, 20, head="bot/a", title="Notes on foo:@me", author="octo")

    word = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=foo:@me"))
    mine = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", "q=author:@me"))

    assert word.status == 200 and [row["number"] for row in word.body["items"]] == [20]
    assert mine.status == 422


def test_head_and_base_match_a_branch_name_by_its_start_in_any_case(wired):
    """GitHub's `head:` and `base:` find a branch by the start of its name in any case (`head:sta` found 399 pull
    requests on 2026-12-04), never by a middle part."""
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}"}
    wired.fake.open_pull(REPO, 20, head="bot/fix-capture", base="main", title="Fix it", author="octo")

    def found(query: str) -> list[int]:
        """The pull request numbers the REST search answers for `query`."""
        answer = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", f"q={query}"))
        assert answer.status == 200
        return [row["number"] for row in answer.body["items"]]

    assert found("head:BOT/fix+base:mai") == [20]
    assert found("head:fix-capture") == []
    assert found("-head:bot/fix") == []


def test_an_unclosed_quote_leaves_its_words_and_qualifiers_read(wired):
    """GitHub answers a search whose quote never closes, reading what follows the quote as plain words and
    qualifiers (`"schema GraphQL` found PR 3481, titled with those words the other way round, on 2026-12-04)."""
    headers = {"authorization": f"Bearer {wired.app().token(REPO, READ)}"}
    wired.fake.open_pull(REPO, 20, head="bot/a", title="Fix the capture", author="octo")
    wired.fake.open_pull(REPO, 21, head="bot/b", title="Fix the capture again", author="octo")
    sent = "q=%22capture+fix+head%3Abot%2Fa"

    words = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", 'q="capture+fix'))
    narrowed = wired.fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", sent))

    assert words.status == 200 and [row["number"] for row in words.body["items"]] == [20, 21]
    assert narrowed.status == 200 and [row["number"] for row in narrowed.body["items"]] == [20]


def _front(wired: Wired, path: str, secret: str | None) -> Any:
    """One GET of `/` or `/rate_limit`, with `secret` in `gh`'s token scheme or with no credential."""
    headers = {"authorization": f"token {secret}"} if secret else {}
    return wired.fake.answer(Call("GET", "api.github.com", path, headers, b""))


def test_the_front_page_answers_anyone_and_names_scopes_only_to_a_sign_in(wired):
    """No credential, a sign-in and a minted token each get GitHub's recorded front page; only the sign-in's answer
    carries its scopes, and a credential nobody holds or one expired gets the recorded 401."""
    real, refused = (json.loads((DATA / "github" / name).read_text()) for name in ("root.json", "bad-credentials.json"))
    token = wired.app().token(REPO, READ)

    bare, signed, app = (_front(wired, "/", secret) for secret in (None, OAUTH, token))
    assert [(each.status, each.body) for each in (bare, signed, app)] == [(200, real)] * 3
    assert "X-Oauth-Scopes" not in bare.headers and "X-Oauth-Scopes" not in app.headers
    assert signed.headers["X-Oauth-Scopes"] == "repo"
    wired.now += 3601
    assert [(each.status, each.body) for each in (_front(wired, "/", s) for s in ("gho_junk", token))] == [
        (401, refused)
    ] * 2


def test_the_rate_limit_answers_in_githubs_recorded_shape_for_each_kind_of_caller(wired):
    """No credential gets the anonymous limits GitHub gave, a sign-in and a minted token the signed-in ones; nothing
    is used yet, each window ends an hour on, and a credential nobody holds gets the recorded 401."""
    anonymous, signed_in = (
        json.loads((DATA / "github" / name).read_text()) for name in ("rate-limit.json", "rate-limit-signed-in.json")
    )
    token = wired.app().token(REPO, READ)

    def limits(body: dict) -> dict[str, int]:
        """Each resource's limit, `rate` among them."""
        return {name: row["limit"] for name, row in [*body["resources"].items(), ("rate", body["rate"])]}

    answers = [_front(wired, "/rate_limit", secret) for secret in (None, OAUTH, token)]
    assert [each.status for each in answers] == [200] * 3
    assert [limits(each.body) for each in answers] == [limits(anonymous), limits(signed_in), limits(signed_in)]
    rows = [row for each in answers for row in [*each.body["resources"].values(), each.body["rate"]]]
    assert {tuple(sorted(row)) for row in rows} == {("limit", "remaining", "reset", "used")}
    assert all(
        (row["used"], row["remaining"], row["reset"]) == (0, row["limit"], int(wired.now) + 3600) for row in rows
    )
    junk = _front(wired, "/rate_limit", "gho_junk")
    assert (junk.status, junk.body) == (401, json.loads((DATA / "github" / "bad-credentials.json").read_text()))
