"""The fake's REST pull request read held to GitHub's recording and to the graph's read of the same pull request,
on a stub git so each test runs in milliseconds (`../evals/apps/contracts/github-rest.md`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from at_support import DATA, app_module

Call, Log = app_module("exchange").Call, app_module("exchange").Log
GithubRest = app_module("fake_github_rest").GithubRest

pytestmark = pytest.mark.usefixtures("github_schema")

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
STRANGER = "gho_eval" + "2" * 28
BASE, HEAD = "alert-triage-eval-fake-github", "alert-triage-eval-fake-github-git"
WRITER = {"name": "Owner", "email": "7+davidbzyk@users.noreply.github.com"}
README = {"path": "README.md", "additions": 3, "deletions": 1, "changeType": "MODIFIED"}
#: What `gh pr view` reads of a pull request's branches, merge test and diff, held against the REST read.
BRANCHES = (
    'query($n: Int!) { repository(owner: "davidbzyk", name: "general-environments") { pullRequest(number: $n) {'
    " headRefOid baseRefOid mergeable mergeStateStatus additions deletions changedFiles commits { totalCount } } } }"
)


def _commit(oid: str, headline: str) -> dict[str, str]:
    """One commit as the git fake lists it, by the owner."""
    stamp = "2026-12-02T00:00:00Z"
    return {"oid": oid, "headline": headline, "body": "", **WRITER, "authored": stamp, "committed": stamp}


class _Branches:
    """`main` and two branches each one commit ahead and merging cleanly; a test pushes to one or moves `main`."""

    def __init__(self) -> None:
        """Each branch's tip, and what each tip holds that `main` does not."""
        self.tips = {"main": "0" * 40, BASE: "1" * 40, HEAD: "2" * 40}
        self.ahead = {"1" * 40: [_commit("1" * 40, "Fix: one")], "2" * 40: [_commit("2" * 40, "Fix: two")]}
        self.files = {"1" * 40: [README], "2" * 40: [README]}
        self.clean = True

    def push(self, branch: str, oid: str, added: dict[str, Any]) -> None:
        """Push one more commit to `branch`, adding a file to its diff."""
        old = self.tips[branch]
        self.tips[branch], self.ahead[oid] = oid, [*self.ahead[old], _commit(oid, "Notes")]
        self.files[oid] = [*self.files[old], added]

    def refs(self, repo: str) -> dict[str, str]:
        """Each branch's tip."""
        return {f"refs/heads/{name}": tip for name, tip in self.tips.items()}

    def holds(self, repo: str) -> bool:
        """Whether `repo` is the target repository, the only one served."""
        return repo == REPO

    def default_branch(self, repo: str) -> str:
        """`main`, for every repository."""
        return "main"

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The commits `head` holds that `main` does not, wherever `main` has moved."""
        return list(self.ahead.get(head, []))

    def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]]:
        """The files `head` changes."""
        return list(self.files.get(head, []))

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """Whether every branch merges into `main` with no conflict."""
        return self.clean


class _World:
    """The REST fake on `_Branches`, with the owner and another account signed in."""

    def __init__(self, tmp_path: Path) -> None:
        """One installation holding the target repository."""
        self.git = _Branches()
        self.log = Log(tmp_path / "calls.jsonl")
        self.fake = GithubRest(
            self.log,
            app_id="42",
            public_key="",
            installations={1: [REPO]},
            users={
                OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"},
                STRANGER: {"login": "octo", "id": 42, "name": "Octo Cat"},
            },
            clock=lambda: 1764652800.0,
            git=self.git,
        )

    def rest(self, method: str, path: str, sent: dict | None = None, secret: str = OWNER) -> Any:
        """Send one REST request under the repository, as `gh api` does with a sign-in's token."""
        body = json.dumps(sent).encode() if sent is not None else b""
        call = Call(method, "api.github.com", f"/repos/{REPO}/{path}", {"authorization": f"token {secret}"}, body)
        return self.fake.answer(call)

    def ask(self, query: str, variables: dict) -> dict:
        """Send one GraphQL request as the owner and return the answer's body."""
        body = json.dumps({"query": query, "variables": variables}).encode()
        answer = self.fake.answer(Call("POST", "api.github.com", "/graphql", {"authorization": f"token {OWNER}"}, body))
        assert answer.status == 200, answer.body
        return dict(answer.body)

    def round(self) -> int:
        """Pull request 1864 with one reviewer's thread; its first comment's id, from the kit's threads read."""
        self.fake.open_pull(REPO, 1864, head=HEAD, title="The fourth fake", author="davidbzyk")
        self.fake.add_thread(REPO, 1864, author="gitar-bot", body="x", path="README.md", line=3, start_line=1)
        read = json.loads((DATA / "gh" / "review-threads.json").read_text())
        pull = self.ask(read["query"], read["variables"] | {"pr": 1864})["data"]["repository"]["pullRequest"]
        return int(pull["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["url"].rpartition("_r")[2])


@pytest.fixture
def world(tmp_path: Path) -> _World:
    """One fake GitHub per test."""
    return _World(tmp_path)


def _read_both(world: _World, number: int) -> dict:
    """The REST read of a pull request, after checking that each value it shares with the graph is the graph's."""
    rest = world.rest("GET", f"pulls/{number}").body
    graph = world.ask(BRANCHES, {"n": number})["data"]["repository"]["pullRequest"]
    assert (rest["head"]["sha"], rest["base"]["sha"]) == (graph["headRefOid"], graph["baseRefOid"])
    assert rest["mergeable"] == {"MERGEABLE": True, "CONFLICTING": False, "UNKNOWN": None}[graph["mergeable"]]
    assert rest["mergeable_state"] == graph["mergeStateStatus"].lower()
    counts = (graph["additions"], graph["deletions"], graph["changedFiles"], graph["commits"]["totalCount"])
    assert (rest["additions"], rest["deletions"], rest["changed_files"], rest["commits"]) == counts
    return dict(rest)


def _fields(pull: dict) -> dict[str, object]:
    """The keys a REST pull request holds at each level a reader descends to."""
    return {
        "top": set(pull),
        "head": set(pull["head"]),
        "base": set(pull["base"]),
        "repo": set(pull["head"]["repo"]),
        "owner": set(pull["head"]["repo"]["owner"]),
        "user": set(pull["user"]),
        "merged_by": set(pull["merged_by"] or {}),
        "links": {name: set(link) for name, link in pull["_links"].items()},
    }


def test_a_sign_in_reads_its_own_pull_requests_on_every_pull_route(world):
    """The owner's sign-in reads the pull request and its reviews and finds it by search; another account gets a
    404 on each read and finds nothing."""
    world.round()

    def found(secret: str) -> int:
        """How many pull requests a search of the repository finds."""
        headers = {"authorization": f"token {secret}"}
        call = Call("GET", "api.github.com", "/search/issues", headers, b"", f"q=repo:{REPO}+is:pr")
        return int(world.fake.answer(call).body["total_count"])

    assert [world.rest("GET", "pulls/1864", secret=s).status for s in (OWNER, STRANGER)] == [200, 404]
    assert [world.rest("GET", "pulls/1864/reviews", secret=s).status for s in (OWNER, STRANGER)] == [200, 404]
    assert [found(secret) for secret in (OWNER, STRANGER)] == [1, 0]


def test_a_rest_pull_request_has_every_field_githubs_recorded_one_has(world):
    """A merged pull request has the recording's keys at every level, its head and base one repository; a Bot author
    lacks only the number and picture the world holds no App for."""
    real = json.loads((DATA / "github" / "pull-1439.json").read_text())
    world.fake.open_pull(REPO, 1864, head=HEAD, title="The fourth fake", author="davidbzyk")
    world.fake.close_pull(REPO, 1864, merged=True)
    world.fake.open_pull(REPO, 1865, head=BASE, title="A bump", author="dependabot")

    merged, bumped = world.rest("GET", "pulls/1864").body, world.rest("GET", "pulls/1865").body

    assert _fields(merged) == _fields(real) and merged["base"]["repo"] == merged["head"]["repo"]
    assert (merged["merged"], merged["state"], merged["mergeable"], merged["mergeable_state"]) == (
        True,
        "closed",
        None,
        "unknown",
    )
    assert (merged["user"]["login"], merged["merged_by"]["login"], merged["author_association"]) == (
        "davidbzyk",
        "davidbzyk",
        "OWNER",
    )
    assert (merged["head"]["label"], merged["head"]["repo"]["default_branch"]) == (f"davidbzyk:{HEAD}", "main")
    links = {key for key in real["head"]["repo"] if key.endswith("url")}
    assert {key: merged["head"]["repo"][key] for key in links} == {key: real["head"]["repo"][key] for key in links}
    same = set(real["user"]) - {"id", "node_id", "avatar_url"}
    assert {key: merged["user"][key] for key in same} == {key: real["user"][key] for key in same}
    assert (bumped["user"]["login"], bumped["user"]["type"], bumped["merged_by"]) == ("dependabot[bot]", "Bot", None)
    assert set(real["user"]) - set(bumped["user"]) == {"id", "avatar_url"}
    assert set(bumped["user"]) < set(real["user"])


def test_the_rest_read_follows_the_branch_as_the_graph_does_through_a_push_and_a_conflict(world):
    """Head commit, merge test and diff counts move with the branch, and at each step agree with the graph."""
    world.fake.open_pull(REPO, 1864, head=HEAD, title="t")
    first = _read_both(world, 1864)
    assert (first["head"]["sha"], first["mergeable"], first["mergeable_state"]) == ("2" * 40, True, "clean")

    world.git.push(HEAD, "3" * 40, {"path": "NOTES.md", "additions": 2, "deletions": 0, "changeType": "ADDED"})
    pushed = _read_both(world, 1864)
    assert pushed["head"]["sha"] == "3" * 40
    assert (pushed["additions"], pushed["changed_files"], pushed["commits"]) == (
        first["additions"] + 2,
        first["changed_files"] + 1,
        first["commits"] + 1,
    )

    world.git.tips["main"], world.git.clean = "4" * 40, False
    conflicted = _read_both(world, 1864)
    assert (conflicted["base"]["sha"], conflicted["mergeable"], conflicted["mergeable_state"]) == (
        "4" * 40,
        False,
        "dirty",
    )


def test_reviews_and_review_comments_show_an_account_as_the_pull_request_read_does(world):
    """The owner's review carries the pull request's `user`; the bot's comment its own account, named as REST does."""
    first = world.round()
    pull = world.rest("GET", "pulls/1864").body
    world.rest("POST", f"pulls/1864/comments/{first}/replies", {"body": "Fixed."})

    reviews = world.rest("GET", "pulls/1864/reviews").body
    comment = world.rest("GET", f"pulls/comments/{first}").body

    assert [row["user"] for row in reviews if row["user"]["type"] == "User"] == [pull["user"]]
    bot = json.loads((DATA / "gh" / "rest-reviews.json").read_text())["answer"][0]["user"]
    assert set(comment["user"]) == set(bot) - {"id", "avatar_url"}
    same = set(bot) - {"id", "avatar_url", "node_id"}
    assert {key: comment["user"][key] for key in same} == {key: bot[key] for key in same}
