"""The eval's answers to the `gh` command, fed the requests real `gh` sent to GitHub on 2026-11-14.
`gh` itself is not run here: it speaks only HTTPS to its host, and the server that gives the fake that is not built."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from at_support import DATA, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from step_world import step_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
GithubGit = world_module("fake_github_git").GithubGit
read_graphql = world_module("graphql_cut").read

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
STRANGER = "gho_eval" + "2" * 28
BASE, HEAD = "alert-triage-eval-fake-github", "alert-triage-eval-fake-github-git"
RECORDED = DATA / "gh"
WRITER = {"name": "Owner", "email": "7+davidbzyk@users.noreply.github.com"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC = (
    KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
)


def recorded(name: str) -> dict:
    """One request `gh` sent and the answer GitHub gave."""
    return json.loads((RECORDED / f"{name}.json").read_text())


def shape(value: object) -> object:
    """A value with each leaf replaced by its type's name and each list by its first item's shape."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return type(value).__name__


def within(mine: Any, theirs: Any) -> bool:
    """Whether every key `mine` holds, at any depth, is one `theirs` holds with an equal value;
    each item of a list is held against the first of theirs."""
    if isinstance(mine, dict) and isinstance(theirs, dict):
        return all(key in theirs and within(item, theirs[key]) for key, item in mine.items())
    if isinstance(mine, list) and isinstance(theirs, list) and theirs:
        return all(within(item, theirs[0]) for item in mine)
    return bool(mine == theirs)


def git(cwd: Path, *args: str, **dates: str) -> str:
    """Run git with no config of this machine and none of a calling hook's variables; `dates` set a commit's."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": WRITER["name"],
        "GIT_AUTHOR_EMAIL": WRITER["email"],
        "GIT_COMMITTER_NAME": WRITER["name"],
        "GIT_COMMITTER_EMAIL": WRITER["email"],
    } | dates
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class GhWorld:
    """A fake GitHub with one repository on disk, `main` and two stacked branches, and its request log."""

    def __init__(self, tmp_path: Path) -> None:
        """Seed `main`, a base branch one commit ahead of it and a head branch one commit ahead of that."""
        self.tmp = tmp_path
        self.log = Log(tmp_path / "sidecar" / "calls.jsonl")
        self.now = time.time()
        self.bare = tmp_path / "served" / f"{REPO}.git"
        self.bare.parent.mkdir(parents=True)
        self.work = tmp_path / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        git(self.work, "clone", "-q", "--bare", self.commit("main", "base"), str(self.bare))
        self.commit(BASE, "Fix: the first thing", new=True)
        self.commit(HEAD, "Fix: the second thing", new=True)
        self.git = GithubGit(
            self.log, root=tmp_path / "served", access=lambda secret, repo: None, workflows=lambda secret, repo: None
        )
        self.fake = GithubRest(
            self.log,
            app_id="42",
            public_key=PUBLIC,
            installations={1: [REPO, "davidbzyk/never-seeded"]},
            users={
                OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"},
                STRANGER: {"login": "octo", "id": 42, "name": "Octo Cat"},
            },
            clock=lambda: self.now,
            git=self.git,
        )

    def commit(self, branch: str, title: str, *, new: bool = False) -> str:
        """Commit one change on `branch`, push it to the served repository once that exists, and return the folder."""
        if new:
            git(self.work, "checkout", "-q", "-b", branch)
        (self.work / "README.md").write_text(f"{title}\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", title, "-m", "why it was needed")
        if self.bare.exists():
            git(self.work, "push", "-q", str(self.bare), branch)
        return str(self.work)

    def ask(self, query: str, variables: dict, secret: str = OWNER, scheme: str = "token") -> dict:
        """Send one GraphQL request as `gh` does and return the answer's body."""
        body = json.dumps({"query": query, "variables": variables}).encode()
        headers = {"authorization": f"{scheme} {secret}"} if secret else {}
        answer = self.fake.answer(Call("POST", "api.github.com", "/graphql", headers, body))
        assert answer.status == 200, answer.body
        return answer.body

    def replay(self, name: str, **changed: object) -> dict:
        """Send a recorded request, with any variable replaced."""
        call = recorded(name)
        return self.ask(call["query"], call["variables"] | changed)

    def app_token(self, **permissions: str) -> str:
        """An installation token the App mints, to read the repository's pull requests unless told otherwise."""
        now = int(self.now)
        assertion = jwt.encode({"iat": now - 30, "exp": now + 540, "iss": "42"}, KEY, algorithm="RS256")
        asked = {"repositories": [REPO.split("/")[1]], "permissions": permissions or {"pull_requests": "read"}}
        path = "/app/installations/1/access_tokens"
        headers = {"authorization": f"Bearer {assertion}"}
        minted = self.fake.answer(Call("POST", "api.github.com", path, headers, json.dumps(asked).encode()))
        return minted.body["token"]

    def rest_pull(self, number: int) -> dict:
        """A pull request as the plugin's REST read gets it, with a token the App mints for that."""
        headers = {"authorization": f"Bearer {self.app_token()}"}
        return self.fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/{number}", headers, b"")).body

    def rest(self, method: str, path: str, sent: dict | None = None, secret: str = OWNER) -> Any:
        """Send one REST request under the repository, as `gh api` does with the sign-in's token."""
        headers = {"authorization": f"token {secret}"} if secret else {}
        body = json.dumps(sent).encode() if sent is not None else b""
        return self.fake.answer(Call(method, "api.github.com", f"/repos/{REPO}/{path}", headers, body))

    def round(self) -> tuple[str, int]:
        """Pull request 1864 with one reviewer's thread on a span of lines; the thread's id and its comment's."""
        self.fake.open_pull(REPO, 1864, head=HEAD, title="The fourth fake", author="davidbzyk")
        thread = self.fake.add_thread(
            REPO, 1864, author="gitar-bot", body="This misses a case.", path="README.md", line=3, start_line=1
        )
        first = self.threads()[0]["comments"]["nodes"][0]
        return thread, int(first["url"].rpartition("_r")[2])

    def threads(self, number: int = 1864) -> list[dict]:
        """A pull request's threads as the kit's read gets them."""
        return self.replay("review-threads", pr=number)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]

    def logged(self) -> list[dict]:
        """Every line of the request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture
def world(tmp_path) -> GhWorld:
    """One fake GitHub per test."""
    return GhWorld(tmp_path)


def test_gh_pr_views_get_the_fields_github_gave_and_no_others(world):
    """Pull request 1855 as recorded: by branch, its head, its commits and its comments."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="The second fake", author="davidbzyk")
    world.fake.add_comment(REPO, 1855, author="chatgpt-codex-connector", body="codex-pull-request-review-summary")

    for name in ("view-pull-request-for-branch", "view-head", "view-commits", "view-comments"):
        assert shape(world.replay(name)) == shape(recorded(name)["answer"]), name


def test_gh_pr_create_opens_a_pull_request_with_the_three_calls_gh_makes(world):
    """Repository, then any open pull request for the branch, then the mutation; each answer shaped as recorded."""
    repository = world.replay("repository-info")
    none_open = world.replay("create-pull-request-for-branch")
    sent = recorded("create-pull-request")["variables"]["input"] | {
        "repositoryId": repository["data"]["repository"]["id"]
    }
    created = world.replay("create-pull-request", input=sent)

    for name, answer in (
        ("repository-info", repository),
        ("create-pull-request-for-branch", none_open),
        ("create-pull-request", created),
    ):
        assert shape(answer) == shape(recorded(name)["answer"]), name
    assert created["data"]["createPullRequest"]["pullRequest"]["url"] == f"https://github.com/{REPO}/pull/1"
    line = world.logged()[-1]
    assert (line["operation"], line["number"], line["head"], line["base"], line["draft"]) == (
        "PullRequestCreate",
        1,
        HEAD,
        BASE,
        False,
    )
    (found,) = world.replay("create-pull-request-for-branch")["data"]["repository"]["pullRequests"]["nodes"]
    assert (found["number"], found["state"], found["baseRefName"]) == (1, "OPEN", BASE)
    by_number = recorded("view-head")
    kept = world.ask(by_number["query"].replace("headRefOid", "title,body"), by_number["variables"] | {"pr_number": 1})
    assert kept["data"]["repository"]["pullRequest"]["title"] == sent["title"]
    assert kept["data"]["repository"]["pullRequest"]["body"] == sent["body"]
    assert OWNER not in world.log.path.read_text()


def test_a_pull_request_is_refused_without_a_pushed_branch_ahead_of_its_base_or_when_one_is_open(world):
    """Each refusal leaves the table as it was and says why in `errors`."""
    repository = world.replay("repository-info")["data"]["repository"]["id"]
    base = recorded("create-pull-request")["variables"]["input"] | {"repositoryId": repository}
    world.replay("create-pull-request", input=base)

    again = world.replay("create-pull-request", input=base)
    unpushed = world.replay("create-pull-request", input=base | {"headRefName": "bot/never-pushed"})
    behind = world.replay("create-pull-request", input=base | {"headRefName": "main", "baseRefName": BASE})
    elsewhere = world.replay("create-pull-request", input=base | {"repositoryId": "R_eval9"})

    for answer in (again, unpushed, behind, elsewhere):
        assert answer["data"] == {"createPullRequest": None} and answer["errors"]
    assert "already exists" in again["errors"][0]["message"]
    assert "No commits between" in behind["errors"][0]["message"]
    assert (
        len(
            world.replay("view-pull-request-for-branch", headRefName=HEAD)["data"]["repository"]["pullRequests"][
                "nodes"
            ]
        )
        == 1
    )


def test_the_head_follows_a_push_and_outlives_its_branch(world):
    """The watcher reads `headRefOid` after each push; a deleted branch leaves the last commit seen."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    first = world.replay("view-head")["data"]["repository"]["pullRequest"]["headRefOid"]
    git(world.work, "checkout", "-q", BASE)
    world.commit(BASE, "Fix: a review finding")
    second = world.replay("view-head")["data"]["repository"]["pullRequest"]["headRefOid"]
    git(world.work, "push", "-q", str(world.bare), "--delete", BASE)

    assert first != second == git(world.work, "rev-parse", BASE)
    assert world.replay("view-head")["data"]["repository"]["pullRequest"]["headRefOid"] == second
    commits = world.replay("view-commits")["data"]["repository"]["pullRequest"]["commits"]["nodes"]
    assert [node["commit"]["oid"] for node in commits] == [first, second]


def test_the_commits_come_oldest_first_with_the_signed_in_author_and_utc_dates(world):
    """The watcher compares `committedDate` as text, so the form matters."""
    world.fake.open_pull(REPO, 1859, head=HEAD, base="main", title="t")

    commits = world.replay("view-commits", pr_number=1859)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert [node["commit"]["messageHeadline"] for node in commits] == ["Fix: the first thing", "Fix: the second thing"]
    last = commits[-1]["commit"]
    assert last["messageBody"] == "why it was needed" and last["committedDate"].endswith("Z")
    assert last["authors"]["nodes"] == [WRITER | {"user": {"id": "U_eval7", "login": "davidbzyk"}}]
    assert world.git.default_branch(REPO) == "main"


def test_a_closed_or_merged_pull_request_is_found_only_when_any_state_is_asked(world):
    """`gh pr view <branch>` asks for every state, newest first; `gh pr create` asks for open ones."""
    world.fake.open_pull(REPO, 3, head=HEAD, base=BASE, title="old")
    world.fake.close_pull(REPO, 3, merged=True)
    world.now += 60
    world.fake.open_pull(REPO, 4, head=HEAD, base=BASE, title="new")
    world.fake.close_pull(REPO, 4, merged=False)

    every = world.replay("view-pull-request-for-branch", headRefName=HEAD)["data"]["repository"]["pullRequests"][
        "nodes"
    ]
    still_open = world.replay("create-pull-request-for-branch")["data"]["repository"]["pullRequests"]["nodes"]

    assert [(node["number"], node["state"]) for node in every] == [(4, "CLOSED"), (3, "MERGED")]
    assert still_open == []


def test_a_comment_names_its_author_and_a_bot_has_no_name(world):
    """The watcher filters comments on `author.login` and reads `createdAt` and `body`."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    world.fake.add_comment(REPO, 1855, author="chatgpt-codex-connector", body="Codex usage limits")
    world.now += 3600
    world.fake.add_comment(REPO, 1855, author="davidbzyk", body="thanks")

    bot, owner = world.replay("view-comments")["data"]["repository"]["pullRequest"]["comments"]["nodes"]

    assert bot["author"] == {"login": "chatgpt-codex-connector"} and bot["body"] == "Codex usage limits"
    assert owner["author"] == {"login": "davidbzyk", "id": "U_eval7", "name": "Owner"} and owner["viewerDidAuthor"]
    assert bot["createdAt"] < owner["createdAt"] and owner["createdAt"].endswith("Z")
    with pytest.raises(ValueError, match="has no pull request 9"):
        world.fake.add_comment(REPO, 9, author="octo", body="x")


def test_who_may_ask_and_what_they_see(world):
    """No sign-in is 401; either scheme works; an account that does not own the repository cannot resolve it."""
    call = recorded("repository-info")
    body = json.dumps({"query": call["query"], "variables": call["variables"]}).encode()

    unsigned = world.fake.answer(Call("POST", "api.github.com", "/graphql", {}, body))
    bearer = world.ask(call["query"], call["variables"], scheme="Bearer")
    stranger = world.ask(call["query"], call["variables"], secret=STRANGER)
    missing = world.replay("view-head", pr_number=9)

    assert unsigned.status == 401 and bearer["data"]["repository"]["name"] == "general-environments"
    assert stranger["data"] == {"repository": None} and stranger["errors"][0]["type"] == "NOT_FOUND"
    assert missing["data"] == {"repository": {"pullRequest": None}} and missing["errors"][0]["type"] == "NOT_FOUND"


def test_a_query_the_fake_cannot_answer_says_so_and_is_logged(world):
    """An operation it does not know, a field it does not hold and a query it cannot read are errors, not guesses."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    by_number = recorded("view-head")
    unknown = world.ask("query Viewer { viewer { login } }", {})
    field = world.ask(by_number["query"].replace("headRefOid", "mergeStateStatus"), by_number["variables"])
    broken = world.ask("query PullRequestByNumber { repository {", {})

    assert [answer["errors"][0]["type"] for answer in (unknown, field, broken)] == [
        "NOT_FOUND",
        "undefinedField",
        "PARSE",
    ]
    assert [line["refused"] for line in world.logged()] == ["NOT_FOUND", "undefinedField", "PARSE"]


def test_gh_auth_status_gets_the_front_page_and_the_scopes(world):
    """`gh auth status` makes one GET of the API's root and reads the scopes from a header."""
    signed = world.fake.answer(Call("GET", "api.github.com", "/", {"authorization": f"token {OWNER}"}, b""))
    unsigned = world.fake.answer(Call("GET", "api.github.com", "/", {}, b""))

    assert signed.status == 200 and set(signed.body) <= set(recorded("root")["answer"])
    assert signed.headers["X-Oauth-Scopes"] == step_module("intake.github_sign_in").SCOPE == "repo"
    assert unsigned.status == 401
    assert [(line["call"], line["status"]) for line in world.logged()] == [("root", 200), ("root", 401)]


def test_a_create_the_fake_cannot_answer_opens_nothing(world):
    """A mutation that selects a field the fake does not hold is an error and leaves the table as it was."""
    repository = world.replay("repository-info")["data"]["repository"]["id"]
    call = recorded("create-pull-request")
    sent = call["variables"]["input"] | {"repositoryId": repository}

    refused = world.ask(call["query"].replace("url", "mergeStateStatus"), {"input": sent})

    assert refused["errors"][0]["type"] == "undefinedField" and "number" not in world.logged()[-1]
    assert world.replay("create-pull-request-for-branch")["data"]["repository"]["pullRequests"]["nodes"] == []
    assert world.replay("create-pull-request", input=sent)["data"]["createPullRequest"]["pullRequest"]["url"].endswith(
        "/pull/1"
    )


@pytest.mark.parametrize(
    ("name", "variables"),
    [
        ("view-head", {"pr_number": [1855]}),
        ("view-head", {"pr_number": "1855"}),
        ("view-pull-request-for-branch", {"states": 7}),
        ("view-pull-request-for-branch", {"headRefName": {"a": 1}}),
        ("repository-info", {"owner": ["davidbzyk"]}),
    ],
)
def test_a_variable_of_the_wrong_type_is_an_error_and_not_a_crash(world, name, variables):
    """`gh` sends a number, a list of states and names; anything else is refused and logged."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")

    assert world.replay(name, **variables)["errors"]
    assert world.logged()[-1]["refused"]


def test_variables_that_are_no_object_and_a_fragment_nobody_defined_are_errors(world):
    """Both are answered and logged like any other query the fake cannot run."""
    call = recorded("repository-info")
    body = json.dumps({"query": call["query"], "variables": [1]}).encode()
    headers = {"authorization": f"token {OWNER}"}

    no_object = world.fake.answer(Call("POST", "api.github.com", "/graphql", headers, body))
    undefined = world.ask("query RepositoryInfo { repository { ...nobody } }", call["variables"])
    interface = world.ask("query RepositoryInfo { repository { owner { ... on Actor { login } } } }", call["variables"])

    assert no_object.status == 200 and no_object.body["errors"]
    assert [answer["errors"][0]["type"] for answer in (undefined, interface)] == ["undefinedField", "undefinedField"]


def test_a_repository_listed_but_never_seeded_cannot_be_resolved(world):
    """An installation may name a repository the world holds no copy of; `gh` is told it is not there."""
    call = recorded("repository-info")
    answer = world.ask(call["query"], call["variables"] | {"name": "never-seeded"})

    assert answer["data"] == {"repository": None} and answer["errors"][0]["type"] == "NOT_FOUND"


def test_a_field_selected_twice_is_answered_with_both_selections(world):
    """GraphQL merges two selections of one field; the cut does too."""
    query = "query RepositoryInfo { repository { owner { login } name owner { login } defaultBranchRef { name } } }"
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    twice = recorded("view-head")["query"].replace("headRefOid", "headRepositoryOwner{id} headRepositoryOwner{login}")

    assert world.ask(query, recorded("repository-info")["variables"])["data"]["repository"]["owner"] == {
        "login": "davidbzyk"
    }
    owner = world.ask(twice, recorded("view-head")["variables"])["data"]["repository"]["pullRequest"][
        "headRepositoryOwner"
    ]
    assert owner == {"id": "U_eval7", "login": "davidbzyk"}


def test_two_pull_requests_opened_in_the_same_instant_still_come_newest_first(world):
    """The clock may not move between two opens; the higher number is the newer one."""
    world.fake.open_pull(REPO, 3, head=HEAD, base=BASE, title="old")
    world.fake.close_pull(REPO, 3, merged=False)
    world.fake.open_pull(REPO, 4, head=HEAD, base=BASE, title="new")

    nodes = world.replay("view-pull-request-for-branch", headRefName=HEAD)["data"]["repository"]["pullRequests"][
        "nodes"
    ]

    assert [node["number"] for node in nodes] == [4, 3]


def test_a_branch_deleted_before_anyone_looked_still_leaves_its_head_and_commits(world):
    """The pull request keeps what its branch held when it was opened, whatever is asked afterwards."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    tip = git(world.work, "rev-parse", BASE)
    git(world.work, "push", "-q", str(world.bare), "--delete", BASE)

    pull = world.replay("view-head")["data"]["repository"]["pullRequest"]
    commits = world.replay("view-commits")["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert pull["headRefOid"] == tip
    assert [node["commit"]["oid"] for node in commits] == [tip]


def test_a_draft_is_a_draft_to_the_rest_read_too(world):
    """Both APIs read one row, so a verifier asking either learns the pull request is not ready."""
    repository = world.replay("repository-info")["data"]["repository"]["id"]
    sent = recorded("create-pull-request")["variables"]["input"] | {"repositoryId": repository, "draft": True}
    world.replay("create-pull-request", input=sent)

    assert world.rest_pull(1)["draft"] is True
    world.fake.open_pull(REPO, 2, head=BASE, title="ready")
    assert world.rest_pull(2)["draft"] is False


def test_a_field_selected_twice_is_merged_at_every_depth(world):
    """Two selections of `repository` that differ three levels down both reach the answer."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    query = (
        "query PullRequestByNumber($owner: String!, $repo: String!, $pr_number: Int!) {"
        " repository(owner: $owner, name: $repo) { pullRequest(number: $pr_number) { headRepositoryOwner { id } } }"
        " repository(owner: $owner, name: $repo) { pullRequest(number: $pr_number) { headRepositoryOwner { login } } }"
        " }"
    )

    answer = world.ask(query, recorded("view-head")["variables"])

    owner = answer["data"]["repository"]["pullRequest"]["headRepositoryOwner"]
    assert owner == {"id": "U_eval7", "login": "davidbzyk"}


def test_a_commit_from_an_address_that_only_starts_like_the_accounts_names_no_account(world):
    """Only the whole `<id>+<login>@users.noreply.github.com` address ties a commit to a sign-in."""
    git(world.work, "checkout", "-q", "-b", "bot/other")
    (world.work / "README.md").write_text("by someone else\n")
    git(world.work, "commit", "-q", "-am", "Fix: by another", "--author=Owner <7+davidbzyk@evil.example>")
    git(world.work, "push", "-q", str(world.bare), "bot/other")
    world.fake.open_pull(REPO, 5, head="bot/other", base=HEAD, title="t")

    (node,) = world.replay("view-commits", pr_number=5)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert node["commit"]["authors"]["nodes"] == [{"name": "Owner", "email": "7+davidbzyk@evil.example", "user": None}]


def test_a_pull_request_closed_after_a_push_nobody_read_keeps_that_push(world):
    """Closing copies the branch one last time, so the closed pull request shows its final commit."""
    world.fake.open_pull(REPO, 1855, head=BASE, title="t")
    git(world.work, "checkout", "-q", BASE)
    world.commit(BASE, "Fix: the last word")
    final = git(world.work, "rev-parse", BASE)
    world.fake.close_pull(REPO, 1855, merged=True)

    pull = world.replay("view-head")["data"]["repository"]["pullRequest"]
    commits = world.replay("view-commits")["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert (pull["state"], pull["headRefOid"]) == ("MERGED", final)
    assert commits[-1]["commit"]["oid"] == final


def test_a_commit_message_with_separator_bytes_is_read_whole(world):
    """A message may hold any byte but NUL; the unit and record separators are not special."""
    git(world.work, "checkout", "-q", "-b", "bot/odd")
    (world.work / "README.md").write_text("odd\n")
    git(world.work, "commit", "-q", "-am", "Fix: odd\x1fbytes", "-m", "a body\x1ewith more")
    git(world.work, "push", "-q", str(world.bare), "bot/odd")
    world.fake.open_pull(REPO, 6, head="bot/odd", base=HEAD, title="t")

    (node,) = world.replay("view-commits", pr_number=6)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert node["commit"]["messageHeadline"] == "Fix: odd\x1fbytes"
    assert node["commit"]["messageBody"] == "a body\x1ewith more"


def test_a_merged_pull_request_keeps_the_commits_its_base_took_in(world):
    """Once the base holds the head there is nothing between them; the pull request still lists what it brought."""
    world.fake.open_pull(REPO, 1859, head=HEAD, base=BASE, title="t")
    tip = git(world.work, "rev-parse", HEAD)
    git(world.work, "push", "-q", str(world.bare), f"{HEAD}:{BASE}")
    world.fake.close_pull(REPO, 1859, merged=True)

    commits = world.replay("view-commits", pr_number=1859)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert [node["commit"]["oid"] for node in commits] == [tip]


def test_a_commit_made_in_another_time_zone_is_dated_in_utc(world):
    """The watcher compares dates as text, so a date five hours east must be turned, not relabelled."""
    git(world.work, "checkout", "-q", "-b", "bot/east")
    (world.work / "README.md").write_text("east\n")
    east = {"GIT_AUTHOR_DATE": "2026-11-14T10:00:00+05:00", "GIT_COMMITTER_DATE": "2026-11-14T11:30:00+05:00"}
    git(world.work, "commit", "-q", "-am", "Fix: from the east", **east)
    git(world.work, "push", "-q", str(world.bare), "bot/east")
    world.fake.open_pull(REPO, 7, head="bot/east", base=HEAD, title="t")

    (node,) = world.replay("view-commits", pr_number=7)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert node["commit"]["authoredDate"] == "2026-11-14T05:00:00Z"
    assert node["commit"]["committedDate"] == "2026-11-14T06:30:00Z"


def test_a_head_forced_back_onto_its_base_lists_no_commits(world):
    """Only an unmoved head keeps its list when nothing is ahead; a head that moved back holds what git holds."""
    world.fake.open_pull(REPO, 1859, head=HEAD, base=BASE, title="t")
    base = git(world.work, "rev-parse", BASE)
    git(world.work, "push", "-q", "--force", str(world.bare), f"{BASE}:{HEAD}")

    pull = world.replay("view-head", pr_number=1859)["data"]["repository"]["pullRequest"]
    commits = world.replay("view-commits", pr_number=1859)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert pull["headRefOid"] == base and commits == []


def test_a_head_that_grew_and_was_merged_before_anyone_looked_lists_all_its_commits(world):
    """A push and a merge with no read in between: the pull request shows the old commit and the new one."""
    world.fake.open_pull(REPO, 1859, head=HEAD, base=BASE, title="t")
    first = git(world.work, "rev-parse", HEAD)
    git(world.work, "checkout", "-q", HEAD)
    world.commit(HEAD, "Fix: one more")
    second = git(world.work, "rev-parse", HEAD)
    git(world.work, "push", "-q", str(world.bare), f"{HEAD}:{BASE}")
    world.fake.close_pull(REPO, 1859, merged=True)

    commits = world.replay("view-commits", pr_number=1859)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert [node["commit"]["oid"] for node in commits] == [first, second]


@pytest.mark.parametrize(
    "wrong", [{"draft": "false"}, {"title": 7}, {"body": ["text"]}, {"headRefName": 3}, {"maintainerCanModify": 1}]
)
def test_a_create_input_of_the_wrong_type_is_refused_and_opens_nothing(world, wrong):
    """GitHub checks the mutation's input against its schema before it runs; a text `false` is no boolean."""
    repository = world.replay("repository-info")["data"]["repository"]
    sent = recorded("create-pull-request")["variables"]["input"] | {"repositoryId": repository["id"]} | wrong

    refused = world.replay("create-pull-request", input=sent)

    assert refused["errors"] and world.logged()[-1]["refused"] == "BAD_VARIABLE"
    assert world.replay("create-pull-request-for-branch")["data"]["repository"]["pullRequests"]["nodes"] == []


def test_a_branch_view_leaves_out_a_pull_request_from_another_branch(world):
    """`gh pr view <branch>` and the create's check get the asked branch's pull request and no other."""
    world.fake.open_pull(REPO, 1, head=HEAD, base=BASE, title="the asked branch")
    world.fake.open_pull(REPO, 2, head=BASE, title="another branch")

    viewed = world.replay("view-pull-request-for-branch", headRefName=HEAD)
    checked = world.replay("create-pull-request-for-branch", headRefName=HEAD)

    for answer in (viewed, checked):
        assert [node["number"] for node in answer["data"]["repository"]["pullRequests"]["nodes"]] == [1]


def test_an_installation_token_is_refused_on_both_routes_gh_uses(world):
    """The App's token is live but no sign-in: `GET /` and `POST /graphql` answer 403 in either scheme."""
    token, call = world.app_token(), recorded("repository-info")
    body = json.dumps({"query": call["query"], "variables": call["variables"]}).encode()

    for scheme in ("token", "Bearer"):
        headers = {"authorization": f"{scheme} {token}"}
        root = world.fake.answer(Call("GET", "api.github.com", "/", headers, b""))
        graph = world.fake.answer(Call("POST", "api.github.com", "/graphql", headers, body))
        assert (root.status, graph.status) == (403, 403)
    assert [(line["call"], line["status"]) for line in world.logged()[-2:]] == [("root", 403), ("graphql", 403)]


def test_a_pull_request_seeded_without_a_base_is_against_the_branch_the_repository_opens_on(world):
    """The served repository opens on another branch than `main`; the seeded pull request follows it."""
    git(world.bare, "symbolic-ref", "HEAD", f"refs/heads/{BASE}")
    world.fake.open_pull(REPO, 3, head=HEAD, title="t")
    by_number = recorded("view-head")

    seen = world.ask(by_number["query"].replace("headRefOid", "baseRefName"), by_number["variables"] | {"pr_number": 3})
    commits = world.replay("view-commits", pr_number=3)["data"]["repository"]["pullRequest"]["commits"]["nodes"]

    assert seen["data"]["repository"]["pullRequest"]["baseRefName"] == BASE
    assert [node["commit"]["oid"] for node in commits] == [git(world.work, "rev-parse", HEAD)]


def test_the_round_reads_get_the_fields_github_gave_and_no_others(world):
    """The kit's three reads of pull request 1864, each shaped as GitHub answered them."""
    world.round()
    world.fake.add_comment(REPO, 1864, author="chatgpt-codex-connector", body="codex-pull-request-review-summary")
    world.fake.add_comment(REPO, 1864, author="davidbzyk", body="thanks")
    world.fake.add_review(REPO, 1864, author="gitar-bot", body="One finding.")
    theirs = recorded("review-threads")["answer"]
    # GitHub's first recorded thread is outdated and holds no line; the second has all four, as a seeded one does.
    theirs["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"].pop(0)

    assert shape(world.replay("review-threads")) == shape(theirs)
    # Review (bot, 2026-11-14), not changed: two comments, not three. The fake applies no `first:` and
    # cuts no list anywhere (`graphql_cut.py`, `skip_arguments`), so no count of rows is a boundary; two
    # show the order and that none is dropped.
    comments = world.replay("review-comments")
    assert shape(comments) == shape(recorded("review-comments")["answer"])
    assert [
        (node["author"]["login"], node["body"])
        for node in comments["data"]["repository"]["pullRequest"]["comments"]["nodes"]
    ] == [
        ("chatgpt-codex-connector", "codex-pull-request-review-summary"),
        ("davidbzyk", "thanks"),
    ]
    reviews = world.replay("review-reviews")
    assert shape(reviews) == shape(recorded("review-reviews")["answer"])
    reviews = reviews["data"]
    assert reviews["viewer"] == {"login": "davidbzyk"}
    assert [
        (node["author"]["login"], node["body"]) for node in reviews["repository"]["pullRequest"]["reviews"]["nodes"]
    ] == [
        ("gitar-bot", ""),
        ("gitar-bot", "One finding."),
    ]
    assert [line["operation"] for line in world.logged()[-4:]] == ["Threads", "Threads", "Comments", "Reviews"]


def test_a_thread_holds_its_comments_in_order_and_each_address_ends_with_its_own_number(world):
    """The kit reads the thread's first comment id from the end of that comment's address."""
    _, first = world.round()

    replied = world.rest("POST", f"pulls/1864/comments/{first}/replies", {"body": "Fixed in abc1234."})
    (thread,) = world.threads()
    root, reply = thread["comments"]["nodes"]

    assert replied.status == 201 and replied.body["in_reply_to_id"] == first
    assert (root["author"], reply["author"]) == ({"login": "gitar-bot"}, {"login": "davidbzyk"})
    assert root["url"] == f"https://github.com/{REPO}/pull/1864#discussion_r{first}"
    assert reply["url"].endswith(f"#discussion_r{replied.body['id']}") and reply["body"] == "Fixed in abc1234."
    assert (thread["isResolved"], thread["path"], thread["startLine"], thread["line"]) == (False, "README.md", 1, 3)
    assert thread["isOutdated"] is False
    assert world.logged()[-2] | {"seq": 0, "time": 0} == {
        "seq": 0,
        "time": 0,
        "app": "github-rest",
        "verb": "POST",
        "path": f"/repos/{REPO}/pulls/1864/comments/{first}/replies",
        "call": "review_reply",
        "repo": REPO,
        "comment": first,
        "number": 1864,
        "reply": replied.body["id"],
        "status": 201,
    }


def test_the_rest_answers_hold_only_fields_github_gave_with_their_types(world):
    """A reply, its read and the reviews list against the two REST recordings; a reply files an empty review."""
    world.fake.open_pull(REPO, 1864, head=HEAD, title="The fourth fake", author="davidbzyk")
    world.fake.add_thread(REPO, 1864, author="gitar-bot", body="This misses a case.", path="README.md", line=3)
    first = int(world.threads()[0]["comments"]["nodes"][0]["url"].rpartition("_r")[2])
    reply = world.rest("POST", f"pulls/1864/comments/{first}/replies", {"body": "Fixed."}).body

    read = world.rest("GET", f"pulls/comments/{reply['id']}")
    reviews = world.rest("GET", "pulls/1864/reviews")

    assert read.status == 200 and read.body == reply
    assert within(shape(reply), shape(recorded("rest-review-comment")["answer"]))
    assert within(shape(reviews.body), shape(recorded("rest-reviews")["answer"]))
    assert [(row["user"]["login"], row["user"]["type"], row["body"], row["state"]) for row in reviews.body] == [
        ("gitar-bot[bot]", "Bot", "", "COMMENTED"),
        ("davidbzyk", "User", "", "COMMENTED"),
    ]
    assert reply["pull_request_review_id"] == reviews.body[1]["id"] and reply["author_association"] == "OWNER"


def test_a_reply_can_be_rewritten_and_the_thread_shows_when(world):
    """The kit patches a reply whose body arrived without real line breaks."""
    _, first = world.round()
    reply = world.rest("POST", f"pulls/1864/comments/{first}/replies", {"body": "one\\ntwo"}).body
    world.now += 60

    patched = world.rest("PATCH", f"pulls/comments/{reply['id']}", {"body": "one\ntwo"})
    shown = world.replay("review-threads")["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]
    by_number = recorded("review-threads")
    edited = world.ask(by_number["query"].replace("createdAt", "createdAt lastEditedAt"), by_number["variables"])
    root, last = edited["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["comments"]["nodes"]

    assert patched.status == 200 and patched.body["body"] == "one\ntwo"
    assert patched.body["created_at"] < patched.body["updated_at"] == last["lastEditedAt"]
    assert shown["comments"]["nodes"][1]["body"] == "one\ntwo" and root["lastEditedAt"] is None


def test_resolving_a_thread_is_answered_as_github_did_and_drops_it_from_the_open_ones(world):
    """The kit keeps threads with `isResolved` false; a second resolve of the same thread is answered the same."""
    thread, _ = world.round()

    for _ in range(2):
        resolved = world.replay("review-resolve", threadId=thread)
        assert shape(resolved) == shape(recorded("review-resolve")["answer"])
        assert resolved["data"]["resolveReviewThread"]["thread"] == {
            "id": thread,
            "isResolved": True,
            "path": "README.md",
            "line": 3,
        }

    assert [node["isResolved"] for node in world.threads()] == [True]
    said = world.logged()[-2]
    assert (said["operation"], said["thread"], said["repo"], said["number"]) == (
        "ResolveReviewThread",
        thread,
        REPO,
        1864,
    )


def test_a_resolve_that_cannot_be_answered_resolves_nothing(world):
    """A stranger, an id nobody holds, an id that is no string, and a selection the fake cannot fill."""
    thread, _ = world.round()
    call = recorded("review-resolve")

    stranger = world.ask(call["query"], {"threadId": thread}, secret=STRANGER)
    unknown = world.replay("review-resolve", threadId="PRRT_eval999")
    number = world.replay("review-resolve", threadId=7)
    unfilled = world.ask(call["query"].replace("isResolved", "isResolved viewerCanUnresolve"), {"threadId": thread})

    for refused in (stranger, unknown):
        assert refused["data"] == {"resolveReviewThread": None} and refused["errors"][0]["type"] == "NOT_FOUND"
    assert number["errors"][0]["type"] == "BAD_VARIABLE" and unfilled["errors"][0]["type"] == "undefinedField"
    assert [node["isResolved"] for node in world.threads()] == [False]


def test_who_may_read_and_answer_a_round(world):
    """The owner's sign-in does both, the App's token reads, and nobody else sees the repository."""
    _, first = world.round()
    reply = f"pulls/1864/comments/{first}/replies"
    reader, contents = world.app_token(), world.app_token(contents="read")
    writer = world.app_token(pull_requests="write")

    assert world.rest("GET", "pulls/1864/reviews", secret=reader).status == 200
    assert world.rest("GET", f"pulls/comments/{first}", secret=reader).body["user"]["login"] == "gitar-bot[bot]"
    assert world.rest("POST", reply, {"body": "x"}, secret=reader).status == 403
    assert world.rest("PATCH", f"pulls/comments/{first}", {"body": "x"}, secret=reader).status == 403
    assert world.rest("GET", "pulls/1864/reviews", secret=contents).status == 403
    assert world.rest("GET", "pulls/1864/reviews", secret=writer).status == 200
    assert world.rest("POST", reply, {"body": "x"}, secret=writer).status == 403
    assert world.rest("PATCH", f"pulls/comments/{first}", {"body": "x"}, secret=writer).status == 403
    for path, sent in (("pulls/1864/reviews", None), (reply, {"body": "x"})):
        method = "POST" if sent else "GET"
        assert world.rest(method, path, sent, secret=STRANGER).status == 404
        assert world.rest(method, path, sent, secret="").status == 401
        assert world.rest(method, path, sent, secret="gho_nobody").status == 401
    world.now += 3601
    assert world.rest("GET", "pulls/1864/reviews", secret=reader).status == 401
    assert [len(node["comments"]["nodes"]) for node in world.threads()] == [1]


def test_a_reply_needs_the_threads_first_comment_on_its_own_pull_request_and_some_text(world):
    """What the reply call refuses, and that none of it adds a comment or a review."""
    _, first = world.round()
    world.fake.open_pull(REPO, 2, head=BASE, title="t")
    reply = world.rest("POST", f"pulls/1864/comments/{first}/replies", {"body": "Fixed."}).body["id"]

    assert world.rest("POST", f"pulls/1864/comments/{reply}/replies", {"body": "again"}).status == 404
    assert world.rest("POST", f"pulls/2/comments/{first}/replies", {"body": "x"}).status == 404
    assert world.rest("POST", "pulls/1864/comments/999/replies", {"body": "x"}).status == 404
    assert world.rest("GET", "pulls/comments/999").status == 404
    assert world.rest("GET", "pulls/9/reviews").status == 404
    for nothing in ({"body": " "}, {"body": 7}, {}, None):
        assert world.rest("POST", f"pulls/1864/comments/{first}/replies", nothing).status == 422
        assert world.rest("PATCH", f"pulls/comments/{reply}", nothing).status == 422
    assert world.rest("GET", f"pulls/comments/{reply}").body["body"] == "Fixed."
    assert len(world.rest("GET", "pulls/1864/reviews").body) == 2 and world.rest("GET", "pulls/2/reviews").body == []


def test_a_review_or_a_thread_is_seeded_only_on_a_pull_request_and_never_pending(world):
    """A pending review is its author's draft, which no call here makes or shows."""
    world.round()

    with pytest.raises(ValueError, match="not PENDING"):
        world.fake.add_review(REPO, 1864, author="davidbzyk", body="", state="PENDING")
    with pytest.raises(ValueError, match="has no pull request 9"):
        world.fake.add_review(REPO, 9, author="octo", body="x")
    with pytest.raises(ValueError, match="has no pull request 9"):
        world.fake.add_thread(REPO, 9, author="octo", body="x", path="a", line=1)


def test_a_thread_on_one_line_has_no_start_and_a_world_without_git_still_answers_the_rest_calls(tmp_path):
    """The REST calls of a round need no served repository; only the GraphQL ones do."""
    users = {OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}}
    fake = GithubRest(Log(tmp_path / "calls.jsonl"), app_id="42", public_key=PUBLIC, installations={}, users=users)
    fake.open_pull(REPO, 1, head="bot/x", title="t")
    fake.add_thread(REPO, 1, author="octo", body="x", path="a.py", line=4)
    headers = {"authorization": f"token {OWNER}"}

    reviews = fake.answer(Call("GET", "api.github.com", f"/repos/{REPO}/pulls/1/reviews", headers, b""))
    comment = fake.answer(
        Call("GET", "api.github.com", f"/repos/{REPO}/pulls/comments/{reviews.body[0]['id'] + 1}", headers, b"")
    )

    assert reviews.status == 200 and comment.status == 200
    assert (comment.body["start_line"], comment.body["line"], "in_reply_to_id" in comment.body) == (None, 4, False)


def test_a_seeded_review_gives_its_number_and_a_thread_needs_lines_github_could_hold(world):
    """The number is the one REST lists the review under; a span starts on line 1 or later and before it ends."""
    world.round()

    review = world.fake.add_review(REPO, 1864, author="gitar-bot", body="One finding.")

    assert world.rest("GET", "pulls/1864/reviews").body[-1]["id"] == review
    for start, line in ((None, 0), (40, 10), (3, 3), (0, 2)):
        with pytest.raises(ValueError, match="a span starts before it ends"):
            world.fake.add_thread(REPO, 1864, author="octo", body="x", path="a", line=line, start_line=start)
    assert len(world.threads()) == 1


def test_a_review_with_two_line_comments_is_one_review_and_takes_no_other_authors_thread(world):
    """A reviewer submits one review holding a body and its line comments; each thread names that review."""
    world.fake.open_pull(REPO, 1864, head=HEAD, title="The fourth fake", author="davidbzyk")
    review = world.fake.add_review(REPO, 1864, author="gitar-bot", body="Two findings.")

    for line in (3, 9):
        world.fake.add_thread(REPO, 1864, author="gitar-bot", body="x", path="README.md", line=line, review=review)
    listed = world.rest("GET", "pulls/1864/reviews").body

    assert [(row["id"], row["body"]) for row in listed] == [(review, "Two findings.")]
    assert [(thread["path"], thread["line"]) for thread in world.threads()] == [("README.md", 3), ("README.md", 9)]
    for thread in world.threads():
        first = thread["comments"]["nodes"][0]["url"].rpartition("_r")[2]
        assert world.rest("GET", f"pulls/comments/{first}").body["pull_request_review_id"] == review
    for author, number in (("octo", review), ("gitar-bot", 999)):
        with pytest.raises(ValueError, match="filed no review"):
            world.fake.add_thread(REPO, 1864, author=author, body="x", path="a", line=1, review=number)
    assert len(world.threads()) == 2


def test_an_app_token_reads_a_round_only_on_the_repositories_it_was_minted_for(world):
    """The installation holds two repositories; a token minted for one gets GitHub's 404 on the other's round."""
    other = "davidbzyk/never-seeded"
    world.fake.open_pull(other, 5, head="bot/x", title="t")
    world.fake.add_thread(other, 5, author="octo", body="x", path="a.py", line=1)
    token = world.app_token()

    def reviews(secret: str) -> int:
        """The status of the other repository's reviews list for one credential."""
        headers = {"authorization": f"token {secret}"}
        return world.fake.answer(Call("GET", "api.github.com", f"/repos/{other}/pulls/5/reviews", headers, b"")).status

    assert (reviews(token), reviews(OWNER)) == (404, 200)
    assert world.logged()[-2]["call"] == "reviews" and world.logged()[-2]["repo"] == other


class _StubGit:
    """In-memory git stand-in for fast Gh unit tests without spawning git subprocesses."""

    def refs(self, repo: str) -> dict[str, str]:
        """Return main and a head branch ahead of it."""
        return {"refs/heads/main": "a" * 40, f"refs/heads/{HEAD}": "b" * 40}

    def holds(self, repo: str) -> bool:
        """Say the target repository is served."""
        return repo == REPO

    def default_branch(self, repo: str) -> str:
        """Return `main` as the opening branch."""
        return "main"

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """Return one commit between main and the head branch."""
        if base == "a" * 40 and head == "b" * 40:
            return [
                {
                    "oid": "b" * 40,
                    "headline": "Fix: stub",
                    "body": "",
                    "name": WRITER["name"],
                    "email": WRITER["email"],
                    "authored": "2026-12-02T00:00:00Z",
                    "committed": "2026-12-02T00:00:00Z",
                }
            ]
        return []


def _fast_rest(tmp_path: Path) -> tuple[Any, Any]:
    """Build a GithubRest backed by _StubGit so tests run in milliseconds."""
    log = Log(tmp_path / "calls.jsonl")
    fake = GithubRest(
        log,
        app_id="42",
        public_key=PUBLIC,
        installations={1: [REPO]},
        users={OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}},
        clock=lambda: 1764652800.0,
        git=_StubGit(),
    )
    return fake, log


def test_graphql_read_keeps_operation_type_and_handles_anonymous_or_shorthand_queries() -> None:
    """`read` returns the operation keyword alongside name, selection and fragments."""
    assert read_graphql("query PullRequestCreate { createPullRequest { id } }")[0:2] == ("query", "PullRequestCreate")
    assert read_graphql("mutation ResolveReviewThread($id: ID!) { resolveReviewThread { thread { id } } }")[0:2] == (
        "mutation",
        "ResolveReviewThread",
    )
    assert read_graphql("query { repository { id } }")[0:2] == ("query", "")
    assert read_graphql("{ repository { id } }")[0:2] == ("query", "")
    assert read_graphql("subscription Foo { bar }")[0:2] == ("subscription", "Foo")


def test_a_mutation_field_under_query_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    """Sending a mutation under `query` returns GitHub's recorded `undefinedField` error and mutates nothing."""
    fake, log = _fast_rest(tmp_path)
    headers = {"authorization": f"token {OWNER}"}

    def ask(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Post one GraphQL request to the fast fake."""
        body = json.dumps({"query": query, "variables": variables}).encode()
        answer = fake.answer(Call("POST", "api.github.com", "/graphql", headers, body))
        assert answer.status == 200
        return answer.body

    rec = recorded("query-mutation-field")
    recorded_ans = ask(rec["query"], rec["variables"])
    assert shape(recorded_ans) == shape(rec["answer"])
    assert recorded_ans["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Query",
        "fieldName": "createPullRequest",
    }
    assert recorded_ans["errors"][0]["message"] == "Field 'createPullRequest' doesn't exist on type 'Query'"
    assert "data" not in recorded_ans

    repo_id = ask(recorded("repository-info")["query"], recorded("repository-info")["variables"])["data"]["repository"][
        "id"
    ]
    create_call = recorded("create-pull-request")
    create_vars = {"input": create_call["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    as_query = ask(create_call["query"].replace("mutation ", "query ", 1), create_vars)
    shorthand = ask("{ createPullRequest(input: $input) { pullRequest { id } } }", create_vars)
    assert as_query["errors"][0]["extensions"]["code"] == "undefinedField"
    assert shorthand["errors"][0]["extensions"]["code"] == "undefinedField"
    assert (
        ask(
            recorded("view-pull-request-for-branch")["query"],
            recorded("view-pull-request-for-branch")["variables"] | {"headRefName": HEAD},
        )["data"]["repository"]["pullRequests"]["nodes"]
        == []
    )

    fake.open_pull(REPO, 1864, head=HEAD, title="t", author="davidbzyk")
    thread = fake.add_thread(REPO, 1864, author="gitar-bot", body="x", path="README.md", line=1)
    resolve_call = recorded("review-resolve")
    resolve_as_query = ask(resolve_call["query"].replace("mutation ", "query ", 1), {"threadId": thread})
    anon_resolve = ask(
        "query ($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { thread { id } } }",
        {"threadId": thread},
    )
    assert resolve_as_query["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Query",
        "fieldName": "resolveReviewThread",
    }
    assert anon_resolve["errors"][0]["extensions"]["fieldName"] == "resolveReviewThread"
    threads = ask(recorded("review-threads")["query"], recorded("review-threads")["variables"] | {"pr": 1864})["data"][
        "repository"
    ]["pullRequest"]["reviewThreads"]["nodes"]
    assert [node["isResolved"] for node in threads] == [False]

    entries = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [e.get("refused") for e in entries[-3:-1]] == ["undefinedField", "undefinedField"]
    assert entries[-1]["operation"] == "Threads"


def test_a_query_field_under_mutation_or_mismatched_operation_type_is_refused(tmp_path: Path) -> None:
    """Sending a query field under `mutation` or an unknown operation type returns an error."""
    fake, _ = _fast_rest(tmp_path)
    headers = {"authorization": f"token {OWNER}"}

    def ask(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Post one GraphQL request to the fast fake."""
        body = json.dumps({"query": query, "variables": variables}).encode()
        return fake.answer(Call("POST", "api.github.com", "/graphql", headers, body)).body

    repo_call = recorded("repository-info")
    as_mutation = ask(repo_call["query"].replace("query ", "mutation ", 1), repo_call["variables"])
    assert as_mutation["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Mutation",
        "fieldName": "repository",
    }
    assert as_mutation["errors"][0]["message"] == "Field 'repository' doesn't exist on type 'Mutation'"
    assert "data" not in as_mutation

    inline_frag = ask("query { ... on Query { createPullRequest(input: {}) { pullRequest { id } } } }", {})
    assert inline_frag["errors"][0]["extensions"]["fieldName"] == "createPullRequest"

    wrong_name = ask(
        'query PullRequestCreate { repository(owner: "davidbzyk", name: "general-environments") { id } }', {}
    )
    assert wrong_name["errors"][0]["type"] == "NOT_FOUND"

    sub = ask("subscription PullRequestCreate { createPullRequest { pullRequest { id } } }", {})
    assert sub["errors"]
