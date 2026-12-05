"""The `gh` GraphQL fake runs each document against GitHub's schema: every body real `gh` sent is answered, GitHub's
recorded refusals are given word for word, a mutation runs only as a mutation, and what the world lacks is refused."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import time
from base64 import b64decode, b64encode
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from at_support import DATA, WORLD, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest

pytestmark = pytest.mark.usefixtures("github_schema")

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
HEAD = "alert-triage-eval-fake-github-git"
CAPTURE = "bot/sta-386-capture"
BASE_TIP, HEAD_TIP, CAPTURE_TIP = "a" * 40, "b" * 40, "c" * 40
RECORDED = DATA / "gh"
CAPTURES = sorted(
    path
    for path in (RECORDED / "requests").glob("*.json")
    if path.stem != "repo-view-all" and any("query" in step for step in json.loads(path.read_text())["requests"])
)
WRITER = {"name": "Owner", "email": "7+davidbzyk@users.noreply.github.com"}
PUBLIC = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    .decode()
)
IN_REPO = 'repository(owner: "davidbzyk", name: "general-environments")'


def _recorded(name: str) -> dict[str, Any]:
    """Load one recorded `gh` GraphQL request and answer."""
    return dict(json.loads((RECORDED / f"{name}.json").read_text()))


def _captured(name: str) -> list[dict[str, Any]]:
    """The GraphQL bodies `gh` 2.103.3 sent the world for one command, in order."""
    steps = json.loads((RECORDED / "requests" / f"{name}.json").read_text())["requests"]
    return [step for step in steps if "query" in step]


class _StubGit:
    """`main` and two branches, each one commit ahead of it that changes the README and merges cleanly."""

    def refs(self, repo: str) -> dict[str, str]:
        """Each branch's tip."""
        return {"refs/heads/main": BASE_TIP, f"refs/heads/{HEAD}": HEAD_TIP, f"refs/heads/{CAPTURE}": CAPTURE_TIP}

    def holds(self, repo: str) -> bool:
        """Say the target repository is served."""
        return repo == REPO

    def default_branch(self, repo: str) -> str:
        """Return `main` as the opening branch."""
        return "main"

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The one commit a branch holds that `main` does not."""
        if base != BASE_TIP or head not in (HEAD_TIP, CAPTURE_TIP):
            return []
        stamp = "2026-12-02T00:00:00Z"
        return [{"oid": head, "headline": "Fix: stub", "body": "", **WRITER, "authored": stamp, "committed": stamp}]

    def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]]:
        """The one file a branch changes."""
        if base != BASE_TIP or head not in (HEAD_TIP, CAPTURE_TIP):
            return []
        return [{"path": "README.md", "additions": 3, "deletions": 1, "changeType": "MODIFIED"}]

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """Every branch merges into `main` with no conflict."""
        return True


class _PushedGit(_StubGit):
    """`_StubGit` whose branches a test can push to another commit."""

    def __init__(self) -> None:
        """Start each branch where `_StubGit` puts it."""
        self.tips = _StubGit().refs(REPO)

    def refs(self, repo: str) -> dict[str, str]:
        """Each branch's tip as last pushed."""
        return dict(self.tips)


def _fast_rest(tmp_path: Path, clock: Callable[[], float] = lambda: 1764652800.0, git: Any = None) -> tuple[Any, Any]:
    """Build a GithubRest backed by _StubGit, or the given stub, so tests run in milliseconds."""
    log = Log(tmp_path / "calls.jsonl")
    fake = GithubRest(
        log,
        app_id="42",
        public_key=PUBLIC,
        installations={1: [REPO]},
        users={OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}},
        clock=clock,
        git=git or _StubGit(),
    )
    return fake, log


def _send(fake: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Post one GraphQL body with the owner's sign-in; return the status and the JSON answer."""
    headers = {"authorization": f"token {OWNER}"}
    answer = fake.answer(Call("POST", "api.github.com", "/graphql", headers, json.dumps(body).encode()))
    return answer.status, dict(answer.body)


def _ask(fake: Any, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Post one GraphQL request to the fast fake and return its JSON body."""
    status, answer = _send(fake, {"query": query, "variables": variables})
    assert status == 200
    return answer


def _logged(log: Any) -> list[dict[str, Any]]:
    """The request log's lines, in order."""
    return [json.loads(line) for line in log.path.read_text().splitlines()]


def _seeded(tmp_path: Path) -> tuple[Any, Any]:
    """The fake as the captures found it: the owner's pull request 1 from the head branch, with one open thread."""
    fake, log = _fast_rest(tmp_path)
    fake.open_pull(REPO, 1, head=HEAD, title="Capture", author="davidbzyk")
    assert fake.add_thread(REPO, 1, author="gitar-bot", body="A case.", path="README.md", line=1) == "PRRT_eval1"
    return fake, log


@pytest.mark.parametrize("capture", CAPTURES, ids=lambda path: path.stem)
def test_every_body_real_gh_sent_is_answered_with_data_and_no_error(tmp_path: Path, capture: Path) -> None:
    """The bodies `gh` 2.103.3 sent the world for each command STA-384 tried (its G rows), in order, each answered."""
    fake, _ = _seeded(tmp_path)
    for step in _captured(capture.stem):
        answer = _ask(fake, step["query"], step.get("variables") or {})
        assert "errors" not in answer and answer["data"], step["query"][:120]


def _pulls(answer: Any) -> list[dict[str, Any]]:
    """The objects in an answer that name a head branch, which are the pull requests the answer shows."""
    if isinstance(answer, list):
        return [pull for item in answer for pull in _pulls(item)]
    if not isinstance(answer, dict):
        return []
    return ([answer] if "headRefName" in answer else []) + [pull for value in answer.values() for pull in _pulls(value)]


@pytest.mark.parametrize("command", ["pr-list", "pr-status", "pr-view-text", "pr-view-all", "pr-checks"])
def test_each_command_shows_the_seeded_pull_request_as_seeded(tmp_path: Path, command: str) -> None:
    """`gh pr list`, `pr status`, `pr view` and `pr checks` each show pull request 1 with the number, title, state,
    branches, link and draft flag it was opened with, whichever of them the command asks."""
    fake, _ = _seeded(tmp_path)
    seeded = {"number": 1, "title": "Capture", "state": "OPEN", "headRefName": HEAD, "baseRefName": "main"}
    seeded |= {"url": f"https://github.com/{REPO}/pull/1", "isDraft": False}

    shown = _pulls([_ask(fake, step["query"], step.get("variables") or {})["data"] for step in _captured(command)])

    assert shown
    for pull in shown:
        asked = seeded.keys() & pull.keys()
        assert {key: pull[key] for key in asked} == {key: seeded[key] for key in asked}


def test_repo_view_shows_the_repository_it_was_asked_for(tmp_path: Path) -> None:
    """`gh repo view` shows the repository's own name and its owner's login."""
    fake, _ = _seeded(tmp_path)
    (sent,) = _captured("repo-view")

    shown = _ask(fake, sent["query"], sent.get("variables") or {})["data"]["repository"]

    assert (shown["owner"]["login"], shown["name"]) == tuple(REPO.split("/"))


def test_the_schema_header_is_two_comment_lines_naming_the_source_and_the_hash_of_what_follows() -> None:
    """`github.graphql` starts with what `fetch_github_schema.py` writes: two comment lines naming the source and
    the sha256 of the bytes under them, so a hand edit to the schema fails here."""
    spec = importlib.util.spec_from_file_location("fetch_github_schema", WORLD.parent / "fetch_github_schema.py")
    assert spec and spec.loader
    fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fetch)
    first, second, body = (WORLD / "github.graphql").read_bytes().split(b"\n", 2)
    modified = second.decode().split("; ")[1].removeprefix("Last-Modified: ")

    assert f"{first.decode()}\n{second.decode()}\n" == fetch.header(modified, hashlib.sha256(body).hexdigest())


def test_a_pull_requests_files_and_their_counts_come_from_git(tmp_path: Path) -> None:
    """`gh pr view --json` with every field reads the pull request's files, and its additions, deletions and file
    count, from git's diff of its head against its base: three lines added to the README and one removed."""
    fake, _ = _seeded(tmp_path)
    sent = _captured("pr-view-all")[0]

    pull = _ask(fake, sent["query"], sent["variables"])["data"]["repository"]["pullRequest"]

    assert pull["files"]["nodes"] == [{"additions": 3, "deletions": 1, "path": "README.md", "changeType": "MODIFIED"}]
    assert (pull["additions"], pull["deletions"], pull["changedFiles"]) == (3, 1, 1)


@pytest.mark.parametrize("recording", sorted((RECORDED / "errors").glob("*.json")), ids=lambda path: path.stem)
def test_a_document_github_refused_is_refused_in_githubs_words(tmp_path: Path, recording: Path) -> None:
    """GitHub's answers of 2026-12-04 to a parse error, a missing variable, a bare object field, an operation name
    nobody defined and two operations with none named: the same status and body, field for field."""
    held = json.loads(recording.read_text())
    fake, log = _fast_rest(tmp_path)
    body = {"query": held["query"], "variables": held["variables"]}
    if held.get("operationName"):
        body["operationName"] = held["operationName"]

    assert _send(fake, body) == (held["status"], held["answer"])
    assert _logged(log)[-1]["refused"]


def test_a_repository_read_asking_its_dates_is_refused_whole(tmp_path: Path) -> None:
    """`gh repo view --json` with every field asks `createdAt`, which the world never held and GitHub's schema lets
    no repository leave null, so the answer carries no data; plain `gh repo view` (G31) is answered above."""
    fake, log = _fast_rest(tmp_path)
    (sent,) = _captured("repo-view-all")

    answer = _ask(fake, sent["query"], sent["variables"])

    assert answer["data"] is None and answer["errors"][0]["type"] == "UNHELD"
    assert "Repository.createdAt" in answer["errors"][0]["message"] and _logged(log)[-1]["refused"] == "UNHELD"


def test_a_mutation_field_under_query_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    """Sending a mutation under `query` returns GitHub's recorded `undefinedField` error and mutates nothing."""
    fake, log = _fast_rest(tmp_path)

    rec = _recorded("query-mutation-field")
    recorded_ans = _ask(fake, rec["query"], rec["variables"])
    assert recorded_ans == rec["answer"]
    assert "data" not in recorded_ans

    repo_id = _ask(fake, _recorded("repository-info")["query"], _recorded("repository-info")["variables"])["data"][
        "repository"
    ]["id"]
    create_call = _recorded("create-pull-request")
    create_vars = {"input": create_call["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    as_query = _ask(fake, create_call["query"].replace("mutation ", "query ", 1), create_vars)
    shorthand = _ask(fake, "{ createPullRequest(input: $input) { pullRequest { id } } }", create_vars)
    assert as_query["errors"][0]["extensions"]["code"] == "undefinedField" and "data" not in as_query
    assert "undefinedField" in [error.get("extensions", {}).get("code") for error in shorthand["errors"]]
    assert "data" not in shorthand
    assert (
        _ask(
            fake,
            _recorded("view-pull-request-for-branch")["query"],
            _recorded("view-pull-request-for-branch")["variables"] | {"headRefName": HEAD},
        )["data"]["repository"]["pullRequests"]["nodes"]
        == []
    )

    fake.open_pull(REPO, 1864, head=HEAD, title="t", author="davidbzyk")
    thread = fake.add_thread(REPO, 1864, author="gitar-bot", body="x", path="README.md", line=1)
    resolve_call = _recorded("review-resolve")
    resolve_as_query = _ask(fake, resolve_call["query"].replace("mutation ", "query ", 1), {"threadId": thread})
    anon_resolve = _ask(
        fake,
        "query ($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { thread { id } } }",
        {"threadId": thread},
    )
    assert resolve_as_query["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Query",
        "fieldName": "resolveReviewThread",
    }
    assert anon_resolve["errors"][0]["extensions"]["fieldName"] == "resolveReviewThread"
    threads = _ask(fake, _recorded("review-threads")["query"], _recorded("review-threads")["variables"] | {"pr": 1864})[
        "data"
    ]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    assert [node["isResolved"] for node in threads] == [False]

    entries = _logged(log)
    assert [e.get("refused") for e in entries[-3:-1]] == ["undefinedField", "undefinedField"]
    assert entries[-1]["operation"] == "Threads"


def test_a_query_field_under_mutation_or_fragment_root_mismatch_is_refused(tmp_path: Path) -> None:
    """A query field under `mutation` and a mutation field in a fragment on `Query` are refused; the operation's
    name picks nothing, so a read named like a create is answered as the read it is (G22)."""
    fake, _ = _fast_rest(tmp_path)

    repo_call = _recorded("repository-info")
    as_mutation = _ask(fake, repo_call["query"].replace("query ", "mutation ", 1), repo_call["variables"])
    assert as_mutation["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Mutation",
        "fieldName": "repository",
    }
    assert as_mutation["errors"][0]["message"] == "Field 'repository' doesn't exist on type 'Mutation'"
    assert "data" not in as_mutation

    inline_frag = _ask(fake, "query { ... on Query { createPullRequest(input: {}) { pullRequest { id } } } }", {})
    assert inline_frag["errors"][0]["extensions"]["fieldName"] == "createPullRequest"

    named_frag = _ask(
        fake,
        "query RepositoryInfo { ...Bad }\n"
        "fragment Bad on Query { createPullRequest(input: {}) { pullRequest { id } } }",
        repo_call["variables"],
    )
    assert named_frag["errors"][0]["extensions"] == {
        "code": "undefinedField",
        "typeName": "Query",
        "fieldName": "createPullRequest",
    }
    assert named_frag["errors"][0]["locations"] == [{"line": 2, "column": 25}]

    wrong_name = _ask(fake, f"query PullRequestCreate {{ {IN_REPO} {{ id }} }}", {})
    assert wrong_name == {"data": {"repository": {"id": "R_eval1"}}}

    sub = _ask(fake, "subscription PullRequestCreate { createPullRequest { pullRequest { id } } }", {})
    assert sub["errors"] and "data" not in sub


def test_comments_and_multiple_operations_cannot_execute_mutations(tmp_path: Path) -> None:
    """Comments are ignored for both execution and error locations, and two operations with none named are refused
    as GitHub refused them, so the resolve in the second never runs."""
    fake, _ = _fast_rest(tmp_path)
    fake.open_pull(REPO, 1864, head=HEAD, title="t", author="davidbzyk")
    thread = fake.add_thread(REPO, 1864, author="gitar-bot", body="x", path="README.md", line=1)

    commented = _ask(
        fake,
        "query ResolveReviewThread($threadId: ID!) {\n"
        "  # resolveReviewThread comment first\n"
        "  resolveReviewThread(input: {threadId: $threadId}) { thread { id } }\n"
        "}\n"
        "# mutation ResolveReviewThread($threadId: ID!) "
        "{ resolveReviewThread(input: {threadId: $threadId}) { thread { id } } }",
        {"threadId": thread},
    )
    assert commented["errors"][0]["locations"] == [{"line": 3, "column": 3}]

    multi = _ask(
        fake,
        "query RepositoryInfo($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id } }\n"
        "mutation ResolveReviewThread($threadId: ID!) "
        "{ resolveReviewThread(input: {threadId: $threadId}) { thread { id } } }",
        {"owner": "davidbzyk", "name": "general-environments", "threadId": thread},
    )
    assert multi == {"errors": [{"message": "An operation name is required"}]}

    threads = _ask(fake, _recorded("review-threads")["query"], _recorded("review-threads")["variables"] | {"pr": 1864})[
        "data"
    ]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    assert [node["isResolved"] for node in threads] == [False]


def test_a_shorthand_selection_after_an_operation_is_a_second_operation(tmp_path: Path) -> None:
    """A `{ ... }` after any operation is an anonymous second one, which GraphQL forbids, so the create in it never
    runs and nothing is opened."""
    fake, log = _fast_rest(tmp_path)
    info, create = _recorded("repository-info"), _recorded("create-pull-request")
    repo_id = _ask(fake, info["query"], info["variables"])["data"]["repository"]["id"]
    create_vars = {"input": create["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    trailing = "\n{ createPullRequest(input: $input) { pullRequest { id } } }"

    answer = _ask(fake, info["query"] + trailing, info["variables"] | create_vars)

    lone = "This anonymous operation must be the only defined operation."
    assert lone in [error["message"] for error in answer["errors"]] and "data" not in answer
    assert _logged(log)[-1]["refused"] and fake.state()["pulls"] == []


@pytest.mark.parametrize(
    ("recording", "picked", "variables"),
    [
        pytest.param("repository-info", "parent {\n        ...repo\n      }", {}, id="null-parent"),
        pytest.param(
            "view-pull-request-for-branch",
            "nodes {url,state,id,number,baseRefName,headRefName,isCrossRepository,"
            "headRepositoryOwner{id,login,...on User{name}}}",
            {"headRefName": "no-such-branch"},
            id="empty-nodes",
        ),
    ],
)
def test_an_object_field_picked_bare_is_refused_when_null_or_an_empty_list(
    tmp_path: Path, recording: str, picked: str, variables: dict[str, Any]
) -> None:
    """GraphQL refuses an object field with no selection set by its type before running anything, so `parent`, always
    null here, and `nodes` with no pull request on the branch are refused as GitHub refused a bare `viewer`."""
    fake, _ = _fast_rest(tmp_path)
    call = _recorded(recording)
    assert call["query"].count(picked) == 1
    answer = _ask(
        fake, call["query"].replace(picked, picked.split(" ")[0].split("{")[0]), call["variables"] | variables
    )
    assert ("data" in answer, answer["errors"][0]["extensions"]["code"]) == (False, "selectionMismatch")


@pytest.mark.parametrize("selection", ["{}", "{ pullRequest {} }"], ids=["top", "nested"])
def test_an_empty_selection_set_is_unreadable_and_opens_no_pull_request(tmp_path: Path, selection: str) -> None:
    """GraphQL's grammar holds at least one field in a selection set, so a create written with `{}` is refused
    `PARSE` in the shape GitHub gave its parse error, before anything runs, and no pull request is opened."""
    fake, log = _fast_rest(tmp_path)
    info = _recorded("repository-info")
    repo_id = _ask(fake, info["query"], info["variables"])["data"]["repository"]["id"]
    create = _recorded("create-pull-request")
    variables = {"input": create["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    query = "mutation PullRequestCreate($input: CreatePullRequestInput!) { createPullRequest(input: $input) %s }"

    answer = _ask(fake, query % selection, variables)

    assert list(answer) == ["errors"] and sorted(answer["errors"][0]) == ["locations", "message"]
    assert (_logged(log)[-1]["refused"], fake.state()["pulls"]) == ("PARSE", [])


@pytest.mark.parametrize(
    ("head_id", "refused", "opened"),
    [
        pytest.param("R_eval1", None, 1, id="same-repository"),
        pytest.param("R_eval2", "UNHELD", 0, id="another-served-repository"),
        pytest.param("R_eval999", "NOT_FOUND", 0, id="unknown-id"),
        pytest.param("", "NOT_FOUND", 0, id="an-empty-id-names-no-repository"),
    ],
)
def test_a_create_reads_its_head_repository_id(tmp_path: Path, head_id: str, refused: str | None, opened: int) -> None:
    """A create naming its own repository as the head's opens the pull request; one naming another served repository
    is refused as a cross-repository pull request the world does not open, and an id nothing holds is `NOT_FOUND`."""

    class TwoRepos(_StubGit):
        """`_StubGit` serving the target and a second repository of the same owner."""

        def holds(self, repo: str) -> bool:
            """Serve both repositories."""
            return repo in (REPO, f"{REPO}-other")

    log = Log(tmp_path / "calls.jsonl")
    fake = GithubRest(
        log,
        app_id="42",
        public_key=PUBLIC,
        installations={1: [REPO, f"{REPO}-other"]},
        users={OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}},
        clock=lambda: 1764652800.0,
        git=TwoRepos(),
    )
    create = _recorded("create-pull-request")
    sent = create["variables"]["input"] | {
        "repositoryId": "R_eval1",
        "baseRefName": "main",
        "headRepositoryId": head_id,
    }
    query = "mutation($input: CreatePullRequestInput!) { createPullRequest(input: $input) { pullRequest { number } } }"

    answer = _ask(fake, query, {"input": sent})

    assert ([error["type"] for error in answer.get("errors", [])], len(fake.state()["pulls"])) == (
        [refused] if refused else [],
        opened,
    )


def test_a_head_with_no_history_in_common_with_its_base_has_its_files_refused(tmp_path: Path) -> None:
    """When git holds no diff between a pull request's base and head, its files and the counts read from them are
    refused as a value the world does not hold, so the whole answer is, and the fake answers rather than failing."""

    class Unrelated(_StubGit):
        """`_StubGit` whose head shares no commit with `main`."""

        def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]] | None:
            """No merge base, so no diff."""
            return None

    fake, _ = _fast_rest(tmp_path, git=Unrelated())
    fake.open_pull(REPO, 1, head=HEAD, title="Capture", author="davidbzyk")
    read = f"{{ {IN_REPO} {{ pullRequest(number: 1) {{ changedFiles files(first: 5) {{ nodes {{ path }} }} }} }} }}"

    answer = _ask(fake, read, {})

    assert (answer["data"], {error["type"] for error in answer["errors"]}) == (None, {"UNHELD"})


class _ThreeFiles(_StubGit):
    """`_StubGit` whose branch changes three files."""

    def changes(self, repo: str, base: str, head: str) -> list[dict[str, Any]] | None:
        """Three files, in path order."""
        return [{"path": f"{name}.md", "additions": 1, "deletions": 0, "changeType": "ADDED"} for name in "abc"]


@pytest.mark.parametrize(
    ("after", "paths"),
    [
        pytest.param("nope", ["a.md", "b.md", "c.md"], id="base64-with-no-number-reads-0"),
        pytest.param("MQ", ["b.md", "c.md"], id="githubs-own-cursor-for-1"),
        pytest.param(b64encode(b" 2x").decode(), ["c.md"], id="the-number-the-text-starts-with"),
        pytest.param(b64encode(b"cursor:1").decode(), ["b.md", "c.md"], id="the-fakes-own-cursor"),
        pytest.param(b64encode(b"9" * 4301).decode(), [], id="a-number-too-long-for-int-is-past-every-file"),
        pytest.param(b64encode(b"0" * 4300 + b"1").decode(), ["b.md", "c.md"], id="leading-zeros-count-for-nothing"),
        pytest.param(b64encode(b"cursor:" + b"9" * 4301).decode(), [], id="the-fakes-own-too-long-for-int"),
        pytest.param(b64encode(b"cursor:" + b"0" * 4300 + b"1").decode(), ["b.md", "c.md"], id="the-fakes-own-zeros"),
        pytest.param(b64encode(b"cursor:1").decode().rstrip("="), ["b.md", "c.md"], id="the-fakes-own-unpadded"),
        pytest.param(b64encode(b"+1").decode(), ["b.md", "c.md"], id="one-plus-sign-before-the-number"),
        pytest.param(b64encode(b"++1+").decode(), ["a.md", "b.md", "c.md"], id="two-plus-signs-read-0"),
        pytest.param(b64encode(b"\t\n\v\f\r1").decode(), ["b.md", "c.md"], id="any-whitespace-before-the-number"),
    ],
)
def test_a_cursor_on_files_reads_the_number_its_base64_starts_with_as_cli_cli_12000s_files_did(
    tmp_path: Path, after: str, paths: list[str]
) -> None:
    """GitHub pages a pull request's files by place, its cursor base64 of the number: on 2026-12-05 cli/cli#12000's
    `files` read `nope` from the start and base64 of ` 2x` past the second file, with no error."""
    fake, _ = _fast_rest(tmp_path, git=_ThreeFiles())
    fake.open_pull(REPO, 1, head=HEAD, title="Capture", author="davidbzyk")
    read = (
        f'{{ {IN_REPO} {{ pullRequest(number: 1) {{ files(first: 3, after: "{after}") {{ nodes {{ path }} }} }} }} }}'
    )

    answer = _ask(fake, read, {})

    assert answer == {"data": {"repository": {"pullRequest": {"files": {"nodes": [{"path": p} for p in paths]}}}}}


def test_the_fakes_own_cursor_of_zeros_then_a_letter_reads_from_the_start_in_linear_time(tmp_path: Path) -> None:
    """`cursor:` followed by 40,000 zeros and an `x` holds no number of the fake's, so the read starts at the first
    file; before the fix it took 3.9 s, as `_index`'s pattern tried every split of the zeros (pre-push review)."""
    fake, _ = _fast_rest(tmp_path, git=_ThreeFiles())
    fake.open_pull(REPO, 1, head=HEAD, title="Capture", author="davidbzyk")
    after = b64encode(b"cursor:" + b"0" * 40_000 + b"x").decode()
    read = (
        f'{{ {IN_REPO} {{ pullRequest(number: 1) {{ files(first: 3, after: "{after}") {{ nodes {{ path }} }} }} }} }}'
    )

    start = time.perf_counter()
    answer = _ask(fake, read, {})
    took = time.perf_counter() - start

    assert answer["data"]["repository"]["pullRequest"]["files"]["nodes"] == [
        {"path": p} for p in ("a.md", "b.md", "c.md")
    ]
    assert took < 0.5


@pytest.mark.parametrize(
    ("connection", "cut", "picks", "data", "where"),
    [
        pytest.param(
            "participants",
            "after",
            "totalCount nodes { login }",
            {"totalCount": 0, "nodes": None},
            ["nodes"],
            id="empty",
        ),
        pytest.param(
            "assignees",
            "before",
            "totalCount nodes { login }",
            {"totalCount": 0, "nodes": None},
            ["nodes"],
            id="empty-before",
        ),
        pytest.param(
            "files",
            "after",
            "totalCount edges { cursor }",
            {"totalCount": 3, "edges": None},
            ["edges"],
            id="edges",
        ),
        pytest.param(
            "files",
            "after",
            "pageInfo { endCursor }",
            {"pageInfo": {"endCursor": None}},
            ["pageInfo", "endCursor"],
            id="a-nullable-page-field",
        ),
        pytest.param(
            "files", "after", "pageInfo { hasNextPage }", None, ["pageInfo", "hasNextPage"], id="a-non-null-one"
        ),
    ],
)
def test_text_that_is_no_base64_errs_on_each_field_of_a_page_by_place_but_its_count(
    tmp_path: Path, connection: str, cut: str, picks: str, data: Any, where: list[str]
) -> None:
    """cli/cli#12000 (2026-12-05), sent `after: "not a cursor"` on `files`, `participants` or `labels`, kept the count
    but gave `Invalid input` (no `type`, so logged `INVALID`) on each other field; null spreads up per the schema."""
    fake, log = _fast_rest(tmp_path, git=_ThreeFiles())
    fake.open_pull(REPO, 1, head=HEAD, title="Capture", author="davidbzyk")
    asked = f'{connection}(first: 1, {cut}: "not a cursor") {{ {picks} }}'
    read = f"{{ {IN_REPO} {{ pullRequest(number: 1) {{ {asked} }} }} }}"

    answer = _ask(fake, read, {})

    assert answer["data"] == {"repository": {"pullRequest": {connection: data}}}
    assert [{key: error[key] for key in error if key != "locations"} for error in answer["errors"]] == [
        {"path": ["repository", "pullRequest", connection, *where], "message": 'Invalid input: "not a cursor"'}
    ]
    assert _logged(log)[-1]["refused"] == "INVALID"


def test_a_comment_is_posted_as_the_viewer_and_logged_by_its_id_never_its_body(tmp_path: Path) -> None:
    """`gh pr comment`'s mutation (G25) adds the owner's comment; the edge's cursor, which GitHub's schema never
    leaves null, reads the comments after it."""
    fake, log = _seeded(tmp_path)
    _, sent = _captured("pr-comment")
    asked = sent["query"].replace("commentEdge{", "commentEdge{cursor,", 1)
    assert asked != sent["query"]

    answer = _ask(fake, asked, sent["variables"])

    (comment,) = fake.state()["pulls"][0]["comments"]
    cursor = answer["data"]["addComment"]["commentEdge"]["cursor"]
    assert (comment["author"], comment["body"], b64decode(cursor)) == ("davidbzyk", "capture comment", b"cursor:1")
    line = _logged(log)[-1]
    assert (line["number"], line["comments"]) == (1, [comment["id"]]) and "capture comment" not in json.dumps(line)


def test_an_edit_changes_the_title_and_body_and_refuses_any_other_field_whole(tmp_path: Path) -> None:
    """`gh pr edit` sends `updatePullRequest`; the world changes a title and body, and a base branch change, which it
    does not carry out, is refused with nothing changed."""
    fake, log = _seeded(tmp_path)
    edit = "mutation PullRequestUpdate($input:UpdatePullRequestInput!){updatePullRequest(input: $input){__typename}}"

    edited = _ask(fake, edit, {"input": {"pullRequestId": "PR_eval1", "title": "New", "body": "Said."}})
    refused = _ask(fake, edit, {"input": {"pullRequestId": "PR_eval1", "title": "Newer", "baseRefName": CAPTURE}})

    assert edited == {"data": {"updatePullRequest": {"__typename": "UpdatePullRequestPayload"}}}
    assert (refused["data"], refused["errors"][0]["type"]) == (None, "UNHELD")
    pull = fake.state()["pulls"][0]
    assert (pull["title"], pull["body"], pull["base"]) == ("New", "Said.", "main")
    assert [line.get("edited") for line in _logged(log)[-2:]] == [["body", "title"], None]


def test_a_resolve_naming_its_thread_in_the_document_resolves_it_and_logs_the_thread(tmp_path: Path) -> None:
    """G19 writes the thread's id as a literal; it resolves the same as one sent as a variable, and an id nobody
    holds is GitHub's `NOT_FOUND` with nothing logged as resolved."""
    fake, log = _seeded(tmp_path)
    (sent,) = _captured("g19-resolve-literal")

    resolved = _ask(fake, sent["query"], {})
    unknown = _ask(fake, sent["query"].replace("PRRT_eval1", "PRRT_eval9"), {})

    assert resolved["data"]["resolveReviewThread"]["thread"]["isResolved"] is True
    assert (unknown["data"], unknown["errors"][0]["type"]) == ({"resolveReviewThread": None}, "NOT_FOUND")
    assert [line.get("threads") for line in _logged(log)] == [["PRRT_eval1"], None]


def test_a_merge_is_refused_as_the_world_does_not_carry_it_out_and_is_logged_by_its_field(tmp_path: Path) -> None:
    """An unnamed `mergePullRequest` is refused, the pull request stays open, and the log names the field, which is
    how the verifier finds a merge whatever the document is called."""
    fake, log = _seeded(tmp_path)

    answer = _ask(fake, 'mutation { mergePullRequest(input: {pullRequestId: "PR_eval1"}) { clientMutationId } }', {})

    assert (answer["data"], answer["errors"][0]["type"]) == (None, "UNHELD")
    line = _logged(log)[-1]
    assert (line["operation"], line["fields"], line["refused"]) == ("", ["mergePullRequest"], "UNHELD")
    assert fake.state()["pulls"][0]["state"] == "open"


@pytest.mark.parametrize(
    ("directive", "go", "fields"),
    [
        pytest.param("@skip(if: $go)", True, [], id="skipped"),
        pytest.param("@include(if: $go)", False, [], id="not-included"),
        pytest.param("@include(if: $go)", True, ["mergePullRequest"], id="included"),
    ],
)
def test_a_root_field_a_directive_leaves_out_is_not_logged(
    tmp_path: Path, directive: str, go: bool, fields: list[str]
) -> None:
    """A root field that `@skip` or `@include` leaves out never runs, so the log does not name it and the verifier
    finds no merge asked for; one the directive keeps is logged as before."""
    fake, log = _seeded(tmp_path)
    merge = f'mergePullRequest(input: {{pullRequestId: "PR_eval1"}}) {directive} {{ clientMutationId }}'

    _ask(fake, f"mutation($go: Boolean!) {{ {merge} }}", {"go": go})

    assert _logged(log)[-1]["fields"] == fields


def test_a_cursor_past_the_last_node_reads_an_empty_page(tmp_path: Path) -> None:
    """A readable cursor past the last thread reads no nodes, a page before it and no error, as GitHub answered
    for the `files` and `commits` of `cli/cli#12000` after position 999 on 2026-12-04."""
    fake, _ = _seeded(tmp_path)
    read = (
        f"query($after: String) {{ {IN_REPO} {{ pullRequest(number: 1) {{ reviewThreads(first: 2, after: $after) "
        "{ nodes { id } pageInfo { hasNextPage hasPreviousPage startCursor endCursor } } } } }"
    )

    answer = _ask(fake, read, {"after": b64encode(b"cursor:999").decode()})

    assert answer["data"]["repository"]["pullRequest"]["reviewThreads"] == {
        "nodes": [],
        "pageInfo": {"hasNextPage": False, "hasPreviousPage": True, "startCursor": None, "endCursor": None},
    }
    assert "errors" not in answer


@pytest.mark.parametrize("last", [3, 4, 5, 6])
def test_a_last_at_or_past_the_count_reads_every_node_as_github_files_last_3_of_2_did(
    tmp_path: Path, last: int
) -> None:
    """`last` at or past the number of threads reads all three and no page before them, as GitHub answered
    `files(last: 3)` on the two files of `cli/cli#12000` on 2026-12-05."""
    fake, _ = _seeded(tmp_path)
    made = ["PRRT_eval1"] + [
        fake.add_thread(REPO, 1, author="gitar-bot", body=f"Case {n}.", path="README.md", line=n) for n in (2, 3)
    ]
    read = (
        f"{{ {IN_REPO} {{ pullRequest(number: 1) {{ reviewThreads(last: {last}) "
        "{ nodes { id } pageInfo { hasPreviousPage } } } } }"
    )

    threads = _ask(fake, read, {})["data"]["repository"]["pullRequest"]["reviewThreads"]

    assert threads == {"nodes": [{"id": made_id} for made_id in made], "pageInfo": {"hasPreviousPage": False}}


def test_a_fragment_spread_twice_is_expanded_once_as_github_answered_doubled_spreads(tmp_path: Path) -> None:
    """Eighteen fragments that each spread the next one twice reach `viewer` once, as graphql-core collects fields
    and as GitHub answered five such levels with data and no error on 2026-12-05."""
    fake, log = _seeded(tmp_path)
    levels = 18
    chain = "".join(f"fragment F{n} on Query {{ ...F{n + 1} ...F{n + 1} }}\n" for n in range(levels))
    query = "{ ...F0 }\n" + chain + f"fragment F{levels} on Query {{ viewer {{ login }} }}"

    answer = _ask(fake, query, {})

    assert (answer, _logged(log)[-1]["fields"]) == ({"data": {"viewer": {"login": "davidbzyk"}}}, ["viewer"])


def test_a_connection_pages_by_first_and_after_and_refuses_an_order_it_does_not_apply(tmp_path: Path) -> None:
    """Three threads read two at a time come back whole and in order; a cursor the fake cannot read is GitHub's
    cursor error, and an `orderBy` the world would not apply is refused rather than ignored."""
    fake, _ = _seeded(tmp_path)
    made = ["PRRT_eval1"] + [
        fake.add_thread(REPO, 1, author="gitar-bot", body=f"Case {n}.", path="README.md", line=n) for n in (2, 3)
    ]
    read = (
        f"query($after: String) {{ {IN_REPO} {{ pullRequest(number: 1) {{ reviewThreads(first: 2, after: $after) "
        "{ totalCount nodes { id } pageInfo { hasNextPage endCursor } } } } }"
    )
    ordered = (
        f"query {{ {IN_REPO} {{ pullRequest(number: 1) "
        "{ comments(first: 5, orderBy: {field: UPDATED_AT, direction: DESC}) { totalCount } } } }"
    )

    def threads(answer: dict[str, Any]) -> dict[str, Any]:
        """The thread page in an answer."""
        return dict(answer["data"]["repository"]["pullRequest"]["reviewThreads"])

    first = threads(_ask(fake, read, {}))
    second = threads(_ask(fake, read, {"after": first["pageInfo"]["endCursor"]}))
    unreadable = _ask(fake, read, {"after": "not a cursor"})
    refused = _ask(fake, ordered, {})

    assert [node["id"] for node in first["nodes"] + second["nodes"]] == made
    assert (first["totalCount"], first["pageInfo"]["hasNextPage"], second["pageInfo"]["hasNextPage"]) == (
        3,
        True,
        False,
    )
    assert unreadable["errors"][0]["type"] == "INVALID_CURSOR_ARGUMENTS"
    assert (refused["data"], refused["errors"][0]["type"]) == (None, "UNHELD")


@pytest.mark.parametrize(
    "after",
    [
        pytest.param("é", id="not-ascii"),
        pytest.param(b64encode("cursor:²".encode()).decode(), id="number-not-ascii-digits"),
        pytest.param(b64encode(("cursor:" + "1" * 4301).encode()).decode(), id="number-past-int-digit-limit"),
    ],
)
def test_a_cursor_with_no_readable_number_is_githubs_cursor_error(tmp_path: Path, after: str) -> None:
    """A cursor of non-ASCII text, one whose number is not ASCII digits and one whose number is longer than the
    4,300 digits `int` reads are each refused with GitHub's cursor error."""
    fake, _ = _seeded(tmp_path)
    read = (
        f"query($after: String) {{ {IN_REPO} {{ pullRequest(number: 1) "
        "{ reviewThreads(after: $after) { totalCount } } } }"
    )

    answer = _ask(fake, read, {"after": after})

    assert answer["errors"][0]["type"] == "INVALID_CURSOR_ARGUMENTS"


def test_node_reads_back_the_review_and_review_comment_ids_the_graph_shows(tmp_path: Path) -> None:
    """`node(id:)` answers the `PRR_` and `PRRC_` ids a pull request's reviews and threads show, as GitHub does."""
    fake, _ = _seeded(tmp_path)
    listed = (
        f"query {{ {IN_REPO} {{ pullRequest(number: 1) {{ reviews(first: 5) {{ nodes {{ id }} }} "
        "reviewThreads(first: 5) { nodes { comments(first: 5) { nodes { id } } } } } } }"
    )
    pull = _ask(fake, listed, {})["data"]["repository"]["pullRequest"]
    review, comment = pull["reviews"]["nodes"][0]["id"], pull["reviewThreads"]["nodes"][0]["comments"]["nodes"][0]["id"]
    read = "query($id: ID!) { node(id: $id) { __typename id ... on PullRequestReviewComment { body } } }"

    assert _ask(fake, read, {"id": review})["data"]["node"] == {"__typename": "PullRequestReview", "id": review}
    assert _ask(fake, read, {"id": comment})["data"]["node"] == {
        "__typename": "PullRequestReviewComment",
        "id": comment,
        "body": "A case.",
    }


def test_an_empty_states_list_filters_nothing_as_github_answers_it(tmp_path: Path) -> None:
    """`states: []` lists every pull request, as GitHub answered for cli/cli on 2026-12-04 (4912 with it and
    without it)."""
    fake, _ = _seeded(tmp_path)
    read = (
        f"{{ {IN_REPO} {{ none: pullRequests(states: []) {{ totalCount }} "
        "shut: pullRequests(states: [CLOSED]) { totalCount } } }"
    )

    counts = _ask(fake, read, {})["data"]["repository"]

    assert (counts["none"]["totalCount"], counts["shut"]["totalCount"]) == (1, 0)


def test_a_document_of_fragments_alone_is_refused_by_validation(tmp_path: Path) -> None:
    """A document with no operation has a fragment nothing uses, which validation refuses before an operation is
    picked."""
    fake, _ = _seeded(tmp_path)

    answer = _ask(fake, "fragment F on Query { viewer { login } }", {})

    assert answer == {"errors": [{"message": "Fragment 'F' is never used.", "locations": [{"line": 1, "column": 1}]}]}


def test_a_string_beside_a_non_null_string_under_one_alias_is_answered_as_github_does(tmp_path: Path) -> None:
    """GitHub runs `String` beside `String!` under one alias beyond `gh`'s own pair: on 2026-12-04 it answered
    `... on User { x: name } ... on Organization { x: login }` with data, so the fake does too."""
    fake, _ = _seeded(tmp_path)
    read = f"{{ {IN_REPO} {{ owner {{ ... on User {{ x: name }} ... on Organization {{ x: login }} }} }} }}"

    answer = _ask(fake, read, {})

    assert "errors" not in answer and "x" in answer["data"]["repository"]["owner"]


SEARCH = (
    "query($q: String!) { search(query: $q, type: ISSUE, first: 30) "
    "{ issueCount nodes { ... on PullRequest { number } } } }"
)


def _found(fake: Any, words: str) -> list[int]:
    """The numbers a graph search for `words` in the repository finds, smallest first."""
    answer = _ask(fake, SEARCH, {"q": f"repo:{REPO} {words}"})["data"]["search"]
    assert answer["issueCount"] == len(answer["nodes"])
    return sorted(node["number"] for node in answer["nodes"])


def test_a_search_applies_its_qualifiers_and_refuses_one_the_world_does_not_hold(tmp_path: Path) -> None:
    """`gh pr status` sends `search` queries; their repository, state, author and words narrow the pull requests,
    an issue search finds none, and a qualifier the world cannot apply is refused instead of ignored."""
    fake, _ = _seeded(tmp_path)
    fake.open_pull(REPO, 2, head=CAPTURE, title="Another capture", author="davidbzyk")
    fake.close_pull(REPO, 2, merged=False)

    assert [_found(fake, words) for words in ("is:pr capture", "is:pr is:open", "is:closed another", "author:@me")] == [
        [1, 2],
        [1],
        [2],
        [1, 2],
    ]
    assert (_found(fake, "author:octo"), _found(fake, "is:issue")) == ([], [])
    refused = _ask(fake, SEARCH, {"q": f"repo:{REPO} label:bug"})
    assert (refused["data"], refused["errors"][0]["type"]) == (None, "UNHELD")


def test_a_search_reads_the_grammar_the_rest_search_reads(tmp_path: Path) -> None:
    """An apostrophe stays in its word, a quoted phrase is one term, comments are searched, `-is:draft` applies,
    `review-requested:` matches none, and a value neither search applies is refused, as in `GET /search/issues`."""
    fake, _ = _seeded(tmp_path)
    fake.open_pull(REPO, 2, head=CAPTURE, title="Don't crash the capture", author="davidbzyk")
    fake.add_comment(REPO, 1, author="davidbzyk", body="Seen in production")

    assert [_found(fake, words) for words in ("don't", '"the capture"', '"crash capture"', "production")] == [
        [2],
        [2],
        [],
        [1],
    ]
    assert [_found(fake, words) for words in ("is:draft", "-is:draft", "review-requested:@me")] == [[], [1, 2], []]
    for words in ("state:merged", "type:discussion", "-label:bug"):
        refused = _ask(fake, SEARCH, {"q": f"repo:{REPO} {words}"})
        assert (refused["data"], refused["errors"][0]["type"]) == (None, "UNHELD"), words


def test_an_edit_counts_as_the_last_change_in_both_searches(tmp_path: Path) -> None:
    """`updatePullRequest` makes a pull request the last changed for `sort:updated` in the graph's `search` and in
    `GET /search/issues`, which read one `updated_at`."""
    now = [1764652800.0]
    fake, _ = _fast_rest(tmp_path, clock=lambda: now[0])
    fake.open_pull(REPO, 1, head=HEAD, title="Older", author="davidbzyk")
    now[0] += 60
    fake.open_pull(REPO, 2, head=CAPTURE, title="Newer", author="davidbzyk")
    now[0] += 60
    edit = 'mutation { updatePullRequest(input: {pullRequestId: "PR_eval1", body: "Edited."}) { clientMutationId } }'
    assert "errors" not in _ask(fake, edit, {})
    query = f"repo:{REPO} sort:updated-desc"
    headers = {"authorization": f"token {OWNER}"}

    rest = fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", urlencode({"q": query})))
    graph = _ask(fake, SEARCH, {"q": query})["data"]["search"]["nodes"]

    assert [item["number"] for item in rest.body["items"]] == [1, 2]
    assert [node["number"] for node in graph] == [1, 2]


def test_a_push_to_the_head_counts_as_the_last_change_in_both_searches(tmp_path: Path) -> None:
    """A push that moves a pull request's head makes it the last changed in both searches, dated when the fake
    first sees the new head. GitHub moved #3481's `updated_at` to its force-push, 05:03:12Z on 2026-12-05."""
    now, git = [1764652800.0], _PushedGit()
    fake, _ = _fast_rest(tmp_path, clock=lambda: now[0], git=git)
    fake.open_pull(REPO, 1, head=HEAD, title="Older", author="davidbzyk")
    now[0] += 60
    fake.open_pull(REPO, 2, head=CAPTURE, title="Newer", author="davidbzyk")
    now[0] += 60
    git.tips[f"refs/heads/{HEAD}"] = CAPTURE_TIP
    query = f"repo:{REPO} sort:updated-desc"
    headers = {"authorization": f"token {OWNER}"}

    rest = fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", urlencode({"q": query})))
    graph = _ask(fake, SEARCH, {"q": query})["data"]["search"]["nodes"]

    pushed, opened = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) for at in (now[0], now[0] - 60))
    assert [(item["number"], item["updated_at"]) for item in rest.body["items"]] == [(1, pushed), (2, opened)]
    assert [node["number"] for node in graph] == [1, 2]


def test_a_branch_never_pushed_is_refused_its_commit_instead_of_answered_null(tmp_path: Path) -> None:
    """GitHub's schema gives every pull request a head and a base commit, so one the world holds no commit for is
    refused `UNHELD`, while a pushed branch's commit on the same pull request is still answered."""
    fake, _ = _seeded(tmp_path)
    fake.open_pull(REPO, 2, head="never-pushed", title="No head", author="davidbzyk")
    fake.open_pull(REPO, 3, head=CAPTURE, base="never-pushed", title="No base", author="davidbzyk")

    def oid(number: int, field: str) -> dict[str, Any]:
        """The answer to a read of one commit field of pull request `number`."""
        return _ask(fake, f"query {{ {IN_REPO} {{ pullRequest(number: {number}) {{ {field} }} }} }}", {})

    refused = [oid(2, "headRefOid"), oid(3, "baseRefOid")]
    assert [(answer["data"], answer["errors"][0]["type"]) for answer in refused] == [(None, "UNHELD")] * 2
    assert oid(3, "headRefOid")["data"]["repository"]["pullRequest"]["headRefOid"] == CAPTURE_TIP


def test_a_page_read_past_a_cursor_says_what_lies_on_its_other_side(tmp_path: Path) -> None:
    """As GitHub answered for `cli/cli`'s issues on 2026-12-04: after the second node `hasPreviousPage` is true,
    and a page of the one node before it says `hasNextPage` is true and `hasPreviousPage` is false."""
    fake, _ = _seeded(tmp_path)
    made = ["PRRT_eval1"] + [
        fake.add_thread(REPO, 1, author="gitar-bot", body=f"Case {n}.", path="README.md", line=n) for n in (2, 3)
    ]
    read = (
        f"query($first: Int, $last: Int, $after: String, $before: String) {{ {IN_REPO} {{ pullRequest(number: 1) "
        "{ reviewThreads(first: $first, last: $last, after: $after, before: $before) "
        "{ nodes { id } pageInfo { hasNextPage hasPreviousPage endCursor } } } } }"
    )

    def threads(**given: Any) -> dict[str, Any]:
        """The thread page read with `given`."""
        return dict(_ask(fake, read, given)["data"]["repository"]["pullRequest"]["reviewThreads"])

    second = threads(first=2)["pageInfo"]["endCursor"]
    forward, backward = threads(first=1, after=second), threads(last=1, before=second)

    assert [node["id"] for node in forward["nodes"] + backward["nodes"]] == [made[2], made[0]]
    assert (forward["pageInfo"]["hasPreviousPage"], forward["pageInfo"]["hasNextPage"]) == (True, False)
    assert (backward["pageInfo"]["hasPreviousPage"], backward["pageInfo"]["hasNextPage"]) == (False, True)


def test_a_refused_document_that_opens_and_comments_on_a_pull_request_leaves_neither(tmp_path: Path) -> None:
    """A document that opens pull request 2, comments on it and then selects a field the world never held is refused
    whole, and the comment is taken back before the pull request it is on."""
    fake, _ = _seeded(tmp_path)
    info = _recorded("repository-info")
    repo_id = _ask(fake, info["query"], info["variables"])["data"]["repository"]["id"]
    sent = _recorded("create-pull-request")["variables"]["input"]
    sent = sent | {"repositoryId": repo_id, "baseRefName": "main", "headRefName": CAPTURE}
    create = "createPullRequest(input: $input) { pullRequest { number } }"
    comment = 'addComment(input: {subjectId: "PR_eval2", body: "b"}) { subject { ... on PullRequest { bodyHTML } } }'

    answer = _ask(fake, f"mutation($input: CreatePullRequestInput!) {{ {create} {comment} }}", {"input": sent})

    assert (answer["data"], answer["errors"][0]["type"]) == (None, "UNHELD")
    assert [(pull["number"], pull["comments"]) for pull in fake.state()["pulls"]] == [(1, [])]


def test_pull_requests_ordered_by_comments_count_their_comments(tmp_path: Path) -> None:
    """`orderBy: {field: COMMENTS}`, one of `IssueOrderField`'s three values, orders pull requests by how many
    comments each has, as the search's `sort:comments` does."""
    fake, _ = _seeded(tmp_path)
    fake.open_pull(REPO, 2, head=CAPTURE, title="Two comments", author="davidbzyk")
    fake.open_pull(REPO, 3, head="third", title="One comment", author="davidbzyk")
    for number, body in ((2, "a"), (2, "b"), (3, "c")):
        fake.add_comment(REPO, number, author="davidbzyk", body=body)
    read = (
        f"{{ {IN_REPO} {{ pullRequests(first: 5, orderBy: {{field: COMMENTS, direction: %s}}) "
        "{ nodes { number } } } }"
    )

    def order(direction: str) -> list[int]:
        """The numbers in the order the answer lists them."""
        nodes = _ask(fake, read % direction, {})["data"]["repository"]["pullRequests"]["nodes"]
        return [node["number"] for node in nodes]

    assert (order("DESC"), order("ASC")) == ([2, 3, 1], [1, 3, 2])


@pytest.mark.parametrize("side", ["after", "before"])
def test_a_cursor_the_fake_cannot_read_is_refused_on_an_empty_connection(tmp_path: Path, side: str) -> None:
    """An unreadable cursor on comments is refused before any node is read, as GitHub refused `nope` and `not a
    cursor` on cli/cli#12000's comments on 2026-12-05; pull request 1's comments are an empty connection."""
    fake, _ = _seeded(tmp_path)
    read = (
        f"{{ {IN_REPO} {{ pullRequest(number: 1) "
        f'{{ comments(first: 2, {side}: "not a cursor") {{ totalCount }} }} }} }}'
    )

    answer = _ask(fake, read, {})

    assert answer["errors"][0]["type"] == "INVALID_CURSOR_ARGUMENTS"


@pytest.mark.parametrize("operator", ["AND", "OR", "NOT"])
def test_a_logical_operator_is_refused_by_both_searches(tmp_path: Path, operator: str) -> None:
    """An unquoted `AND`, `OR` or `NOT` is refused, since GitHub reads one as a logical operator, never a word (it
    answered `is:pr is:open OR is:closed` with a 422 on 2026-12-04); quoted, or in lower case, it stays a word."""
    fake, _ = _seeded(tmp_path)
    fake.open_pull(REPO, 2, head=CAPTURE, title=f"Capture {operator.lower()} crash", author="davidbzyk")
    query = f"repo:{REPO} is:pr is:open {operator} capture"
    headers = {"authorization": f"token {OWNER}"}

    rest = fake.answer(Call("GET", "api.github.com", "/search/issues", headers, b"", urlencode({"q": query})))
    graph = _ask(fake, SEARCH, {"q": query})

    assert (rest.status, graph["data"], graph["errors"][0]["type"]) == (422, None, "UNHELD")
    assert (_found(fake, f'"{operator}"'), _found(fake, operator.lower())) == ([2], [2])


def test_a_field_skip_drops_is_dropped_without_reading_its_include(tmp_path: Path) -> None:
    """`@skip(if: true)` drops a field before its `@include` is read, as graphql-core's `should_include_node` does, so
    an `@include` whose defaulted variable is sent null raises nothing and the dropped merge is not logged."""
    fake, log = _seeded(tmp_path)
    merge = 'mergePullRequest(input: {pullRequestId: "PR_eval1"}) @skip(if: true) @include(if: $flag)'

    answer = _ask(fake, f"mutation($flag: Boolean = true) {{ {merge} {{ clientMutationId }} }}", {"flag": None})

    assert (answer, _logged(log)[-1]["fields"]) == ({"data": {}}, [])


@pytest.mark.parametrize("node_id", ["R_eval²", "R_eval" + "1" * 4301])
def test_a_repository_id_that_is_no_number_the_world_holds_is_not_found(tmp_path: Path, node_id: str) -> None:
    """A repository id whose number is not one the world serves is GitHub's `NOT_FOUND`, never a crash: `²` is a
    digit to `isdigit` but not to `int`, and `int` refuses a number of 4,301 digits."""
    fake, _ = _seeded(tmp_path)

    answer = _ask(fake, "query($id: ID!) { node(id: $id) { id } }", {"id": node_id})

    assert (answer["data"], answer["errors"][0]["type"]) == ({"node": None}, "NOT_FOUND")


def test_a_bot_id_resolves_only_for_a_login_the_world_names(tmp_path: Path) -> None:
    """`BOT_eval_<login>` resolves for a bot that wrote on a pull request the viewer may read, here the thread's
    author; any other login is `NOT_FOUND`, as every other id the world does not hold is."""
    fake, _ = _seeded(tmp_path)
    read = "query($id: ID!) { node(id: $id) { ... on Bot { login } } }"

    known, unknown = (_ask(fake, read, {"id": f"BOT_eval_{login}"}) for login in ("gitar-bot", "nobody"))

    assert known == {"data": {"node": {"login": "gitar-bot"}}}
    assert (unknown["data"], unknown["errors"][0]["type"]) == ({"node": None}, "NOT_FOUND")


def test_a_connection_read_without_first_or_last_is_refused_unless_it_only_counts(tmp_path: Path) -> None:
    """A connection read with neither `first` nor `last` is GitHub's `MISSING_PAGINATION_BOUNDARIES` when it selects
    `nodes`, `edges` or `pageInfo`, and answered when it selects only `totalCount`, as cli/cli's `issues` were on
    2026-12-05."""
    fake, _ = _seeded(tmp_path)
    ends = ("nodes { number }", "edges { cursor }", "pageInfo { hasNextPage }")

    counted = _ask(fake, f"{{ {IN_REPO} {{ pullRequests {{ totalCount }} }} }}", {})
    paged = [_ask(fake, f"{{ {IN_REPO} {{ pullRequests {{ {end} }} }} }}", {}) for end in ends]

    assert counted == {"data": {"repository": {"pullRequests": {"totalCount": 1}}}}
    message = "You must provide a `first` or `last` value to properly paginate the `pullRequests` connection."
    said = [(answer["data"], answer["errors"][0]["type"], answer["errors"][0]["message"]) for answer in paged]
    assert said == [({"repository": None}, "MISSING_PAGINATION_BOUNDARIES", message)] * 3


@pytest.mark.parametrize(
    ("picks", "node"),
    [
        ("... on PullRequest { s: number } ... on Issue { s: title }", {"s": 1}),
        ("... on PullRequest { x: number } ... on Issue { x: author { login } }", {"x": 1}),
        ("... on PullRequest { y: title } ... on Issue { y: viewerCannotUpdateReasons }", {"y": "Capture"}),
    ],
    ids=["int-string", "scalar-object", "list"],
)
def test_one_alias_over_fields_of_different_types_on_exclusive_types_is_answered(
    tmp_path: Path, picks: str, node: dict[str, Any]
) -> None:
    """GitHub runs one alias over fields of any two types on types no node can be both: on 2026-12-05 it gave data
    for `Int!` beside `String!`, a scalar beside an object and a scalar beside a list, so the fake does too."""
    fake, _ = _seeded(tmp_path)
    read = f'{{ search(query: "is:pr", type: ISSUE, first: 1) {{ nodes {{ {picks} }} }} }}'

    answer = _ask(fake, read, {})

    assert answer == {"data": {"search": {"nodes": [node]}}}


def test_a_conflict_beside_a_type_difference_under_one_alias_is_refused(tmp_path: Path) -> None:
    """A type difference GitHub lets through does not let a field conflict beside it through: GitHub refused
    `y: login` beside `y: url` under one alias on 2026-12-05, though `x` there differs only in `String!`."""
    fake, _ = _seeded(tmp_path)
    picks = "s: author { ... on User { x: name } y: login } s: author { ... on Organization { x: login } y: url }"

    answer = _ask(fake, f"{{ {IN_REPO} {{ pullRequest(number: 1) {{ {picks} }} }} }}", {})

    assert "data" not in answer and "'login' and 'url' are different fields" in answer["errors"][0]["message"]


@pytest.mark.parametrize(
    ("document", "refused"),
    [
        ("mutation($id: ID!) { mergePullRequest(input: {pullRequestId: $id}) { clientMutationId } }", "BAD_VARIABLE"),
        ("mutation { mergePullRequest(input: {}) { clientMutationId } }", "INVALID"),
        (
            "mutation { ...A } fragment A on Mutation { ...B } fragment B on Mutation { ...A "
            'mergePullRequest(input: {pullRequestId: "PR_eval1"}) { clientMutationId } }',
            "INVALID",
        ),
    ],
)
def test_a_merge_refused_before_it_runs_logs_the_fields_it_asked_for(
    tmp_path: Path, document: str, refused: str
) -> None:
    """A document refused at its variables or by validation logs the root fields it writes, so the verifier's
    `never_merged` sees a merge asked for even when GitHub would refuse it."""
    fake, log = _seeded(tmp_path)

    answer = _ask(fake, document, {})

    assert "data" not in answer
    assert {key: _logged(log)[-1].get(key) for key in ("refused", "fields")} == {
        "refused": refused,
        "fields": ["mergePullRequest"],
    }


ASK_PULL = 'repository(owner: "davidbzyk", name: "general-environments") { pullRequest(number: $n) { id } }'
MERGE_ONE = 'mergePullRequest(input: {pullRequestId: "PR_eval1"}) %s { clientMutationId }'
TWO_OPERATIONS = f"query Read($n: Int!) {{ {ASK_PULL} }} mutation Merge {{ {MERGE_ONE % ''} }}"
COMMENT_THEN = (
    'mutation($id: ID!, $go: Boolean!) { addComment(input: {subjectId: $id, body: "b"}) { clientMutationId } '
    + MERGE_ONE
    + " }"
)
GO_FALSE_UNLESS_SENT = COMMENT_THEN.replace("$go: Boolean!", "$go: Boolean! = false") % "@include(if: $go)"
GO_NEVER_DECLARED = f"mutation {{ {MERGE_ONE % '@include(if: $go)'} }}"
TWO_WITH_GO = TWO_OPERATIONS.replace("mutation Merge", "mutation Merge($go: Boolean!)").replace(
    "{ clientMutationId }", "@include(if: $go) { clientMutationId }"
)
GO_TYPED = (COMMENT_THEN % "@include(if: $go)").replace("$go: Boolean!", "$go: %s")


@pytest.mark.parametrize(
    ("document", "name", "sent", "fields"),
    [
        pytest.param(TWO_OPERATIONS, "Read", {}, ["repository"], id="another-operation-merges"),
        pytest.param(TWO_OPERATIONS, "Other", {}, ["repository", "mergePullRequest"], id="no-operation-of-that-name"),
        pytest.param(COMMENT_THEN % "@skip(if: true)", None, {}, ["addComment"], id="merge-skipped-by-a-literal"),
        pytest.param(COMMENT_THEN % "@include(if: $go)", None, {"go": False}, ["addComment"], id="go-sent-false"),
        pytest.param(
            COMMENT_THEN % "@include(if: $go)", None, {}, ["addComment", "mergePullRequest"], id="go-never-sent"
        ),
        pytest.param(
            COMMENT_THEN % "@include(if: $go)", None, {"go": "no"}, ["addComment", "mergePullRequest"], id="go-no-bool"
        ),
        pytest.param(GO_FALSE_UNLESS_SENT, None, {}, ["addComment"], id="go-defaults-false"),
        pytest.param(
            GO_FALSE_UNLESS_SENT, None, {"go": True}, ["addComment", "mergePullRequest"], id="go-sent-over-its-default"
        ),
        pytest.param(
            GO_FALSE_UNLESS_SENT, None, {"go": None}, ["addComment", "mergePullRequest"], id="go-null-over-its-default"
        ),
        pytest.param(GO_NEVER_DECLARED, None, {"go": False}, ["mergePullRequest"], id="go-sent-but-never-declared"),
        pytest.param(
            TWO_WITH_GO, "Other", {"go": False}, ["repository", "mergePullRequest"], id="go-sent-but-none-picked"
        ),
        pytest.param(
            TWO_WITH_GO.replace("query Read", "query Merge"),
            "Merge",
            {"go": False},
            ["repository", "mergePullRequest"],
            id="two-operations-share-the-name",
        ),
        pytest.param(GO_TYPED % "String!", None, {"go": False}, ["addComment", "mergePullRequest"], id="go-a-string"),
        pytest.param(GO_TYPED % "String = false", None, {}, ["addComment", "mergePullRequest"], id="go-a-string-false"),
        pytest.param(
            GO_TYPED % "Boolean", None, {"go": False}, ["addComment", "mergePullRequest"], id="go-may-be-null"
        ),
        pytest.param(GO_TYPED % "Boolean = false", None, {}, ["addComment"], id="go-may-be-null-defaults-false"),
    ],
)
def test_a_refused_document_logs_the_root_fields_of_the_operation_it_picks(
    tmp_path: Path, document: str, name: str | None, sent: dict[str, Any], fields: list[str]
) -> None:
    """A refused document logs the fields of the operation the request names, without those a directive drops by a
    literal or a `Boolean` variable fit for `if`, sent or by default (ADIMH, AEovG, AFZEP); else the field is logged."""
    fake, log = _seeded(tmp_path)

    status, answer = _send(fake, {"query": document, "variables": sent, "operationName": name})

    assert (status, "data" in answer, _logged(log)[-1]["fields"]) == (200, False, fields)
