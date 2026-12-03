"""Operation-type enforcement, parser tokens, selection shape and recorded `undefinedField` errors in the `gh`
GraphQL fake."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from at_support import DATA, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
read_graphql = world_module("graphql_cut").read
OBJECT_FIELDS = world_module("graphql_cut").OBJECT_FIELDS

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
HEAD = "alert-triage-eval-fake-github-git"
RECORDED = DATA / "gh"
WRITER = {"name": "Owner", "email": "7+davidbzyk@users.noreply.github.com"}
PUBLIC = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    .decode()
)


def _recorded(name: str) -> dict[str, Any]:
    """Load one recorded `gh` GraphQL request and answer."""
    return dict(json.loads((RECORDED / f"{name}.json").read_text()))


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


def _ask(fake: Any, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """Post one GraphQL request to the fast fake and return its JSON body."""
    headers = {"authorization": f"token {OWNER}"}
    body = json.dumps({"query": query, "variables": variables}).encode()
    answer = fake.answer(Call("POST", "api.github.com", "/graphql", headers, body))
    assert answer.status == 200
    return dict(answer.body)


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
    assert as_query["errors"][0]["extensions"]["code"] == "undefinedField"
    assert shorthand["errors"][0]["extensions"]["code"] == "undefinedField"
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

    entries = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [e.get("refused") for e in entries[-3:-1]] == ["undefinedField", "undefinedField"]
    assert entries[-1]["operation"] == "Threads"


def test_a_query_field_under_mutation_or_fragment_root_mismatch_is_refused(tmp_path: Path) -> None:
    """Sending a query field under `mutation`, a fragment-spread mutation under `query`, or an unknown op errors."""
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

    wrong_name = _ask(
        fake, 'query PullRequestCreate { repository(owner: "davidbzyk", name: "general-environments") { id } }', {}
    )
    assert wrong_name["errors"][0]["type"] == "NOT_FOUND"

    sub = _ask(fake, "subscription PullRequestCreate { createPullRequest { pullRequest { id } } }", {})
    assert sub["errors"]


def test_comments_and_multiple_operations_cannot_execute_mutations(tmp_path: Path) -> None:
    """Comments are ignored for both execution and error locations, and extra operations are refused."""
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
    assert multi["errors"][0]["type"] == "NOT_FOUND"

    threads = _ask(fake, _recorded("review-threads")["query"], _recorded("review-threads")["variables"] | {"pr": 1864})[
        "data"
    ]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    assert [node["isResolved"] for node in threads] == [False]


def test_a_shorthand_selection_after_an_operation_is_a_second_operation(tmp_path: Path) -> None:
    """A `{ ... }` after any operation, shorthand included, is a second one: the fake refuses it and opens nothing."""
    fake, _ = _fast_rest(tmp_path)
    info, create = _recorded("repository-info"), _recorded("create-pull-request")
    repo_id = _ask(fake, info["query"], info["variables"])["data"]["repository"]["id"]
    create_vars = {"input": create["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    trailing = "\n{ createPullRequest(input: $input) { pullRequest { id } } }"

    assert read_graphql(info["query"] + trailing)[0] == "multiple"
    assert read_graphql("{ repository { id } }" + trailing)[0] == "multiple"
    answer = _ask(fake, info["query"] + trailing, info["variables"] | create_vars)
    assert [error["type"] for error in answer.get("errors", [])] == ["NOT_FOUND"]
    assert "repository" not in (answer.get("data") or {})
    branch = _recorded("view-pull-request-for-branch")
    pulls = _ask(fake, branch["query"], branch["variables"] | {"headRefName": HEAD})["data"]["repository"]
    assert pulls["pullRequests"]["nodes"] == []


def test_block_string_escaped_quotes_and_scoped_fragment_locations(tmp_path: Path) -> None:
    """Escaped triple quotes stay inside block strings and locations ignore other root types."""
    fake, _ = _fast_rest(tmp_path)
    repo_id = _ask(fake, _recorded("repository-info")["query"], _recorded("repository-info")["variables"])["data"][
        "repository"
    ]["id"]

    create_call = _recorded("create-pull-request")
    create_vars = {"input": create_call["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    block_query = (
        "mutation PullRequestCreate($input: CreatePullRequestInput!) {\n"
        '  createPullRequest(input: $input, note: """Fix: \\""" ) repository { id } """) {\n'
        "    pullRequest { id }\n"
        "  }\n"
        "}"
    )
    created = _ask(fake, block_query, create_vars)
    assert "errors" not in created and created["data"]["createPullRequest"]["pullRequest"]["id"] == "PR_eval1"

    scoped = _ask(
        fake,
        "fragment M on Mutation { createPullRequest(input: {}) { pullRequest { id } } }\n"
        "query PullRequestCreate {\n"
        "  createPullRequest(input: {}) { pullRequest { id } }\n"
        "}",
        {},
    )
    assert scoped["errors"][0]["locations"] == [{"line": 3, "column": 3}]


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
    """GraphQL refuses an object field with no selection set by its type, so `parent`, always null here, and
    `nodes` with no pull request on the branch are refused like a field that holds an object."""
    fake, _ = _fast_rest(tmp_path)
    call = _recorded(recording)
    assert call["query"].count(picked) == 1
    answer = _ask(
        fake, call["query"].replace(picked, picked.split(" ")[0].split("{")[0]), call["variables"] | variables
    )
    assert (answer["data"], answer["errors"][0]["type"]) == (None, "selectionMismatch")


def test_the_object_fields_are_those_the_recorded_queries_pick_with_selections() -> None:
    """Each field a recorded `gh` query picks with fields under it is in `OBJECT_FIELDS`, and none picked
    without any is, so the registry matches GitHub's own queries."""
    picked: dict[bool, set[str]] = {True: set(), False: set()}

    def walk(picks: list[Any], fragments: dict[str, Any]) -> None:
        """Sort each field under `picks` by whether it has a selection set, following fragments."""
        for kind, name, inner in picks:
            if kind == "field":
                picked[inner is not None].add(name)
            if kind != "field" or inner is not None:
                walk(fragments[name][1] if kind == "spread" else inner, fragments)

    for path in sorted(RECORDED.glob("*.json")):
        query = json.loads(path.read_text()).get("query")
        if query:
            _, _, top, fragments = read_graphql(query)
            walk(top, fragments)
    assert (picked[True] - OBJECT_FIELDS, picked[False] & OBJECT_FIELDS) == (set(), set())


@pytest.mark.parametrize("selection", ["{}", "{ pullRequest {} }"], ids=["top", "nested"])
def test_an_empty_selection_set_is_unreadable_and_opens_no_pull_request(tmp_path: Path, selection: str) -> None:
    """GraphQL's grammar holds at least one field in a selection set, so a create written with `{}` is refused
    `PARSE` before its handler runs, and no pull request is opened."""
    fake, _ = _fast_rest(tmp_path)
    info = _recorded("repository-info")
    repo_id = _ask(fake, info["query"], info["variables"])["data"]["repository"]["id"]
    create = _recorded("create-pull-request")
    variables = {"input": create["variables"]["input"] | {"repositoryId": repo_id, "baseRefName": "main"}}
    query = "mutation PullRequestCreate($input: CreatePullRequestInput!) { createPullRequest(input: $input) %s }"
    answer = _ask(fake, query % selection, variables)
    assert (answer["data"], answer["errors"][0]["type"], fake.state()["pulls"]) == (None, "PARSE", [])
