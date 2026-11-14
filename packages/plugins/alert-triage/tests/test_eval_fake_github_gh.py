"""The eval's answers to the `gh` command, fed the requests real `gh` sent to GitHub on 2026-11-14.
`gh` itself is not run here: it speaks only HTTPS to its host, and the server that gives the fake that is not built."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from at_support import DATA, world_module

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
GithubGit = world_module("fake_github_git").GithubGit

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
STRANGER = "gho_eval" + "2" * 28
BASE, HEAD = "alert-triage-eval-fake-github", "alert-triage-eval-fake-github-git"
RECORDED = DATA / "gh"
WRITER = {"name": "Owner", "email": "7+davidbzyk@users.noreply.github.com"}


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


def git(cwd: Path, *args: str) -> str:
    """Run git with no config of this machine and none of a calling hook's variables."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": WRITER["name"],
        "GIT_AUTHOR_EMAIL": WRITER["email"],
        "GIT_COMMITTER_NAME": WRITER["name"],
        "GIT_COMMITTER_EMAIL": WRITER["email"],
    }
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
        self.git = GithubGit(self.log, root=tmp_path / "served", access=lambda secret, repo: None)
        self.fake = GithubRest(
            self.log,
            app_id="42",
            public_key="",
            installations={1: [REPO]},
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
    assert commits == [] or commits[-1]["commit"]["oid"] == second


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
    assert "repo" in signed.headers["X-Oauth-Scopes"] and unsigned.status == 401
    assert [(line["call"], line["status"]) for line in world.logged()] == [("root", 200), ("root", 401)]
