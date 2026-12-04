"""`finish report`'s gate read (`GATE_QUERY`, sent with no operation name) through the world's router, parsed by
the plugin's own `finish`, so a run can end `ready` only when the fake shows the head clear."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from alert_triage.execute import finish
from at_support import DATA, world_module
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

Call, Log = world_module("exchange").Call, world_module("exchange").Log
GithubRest = world_module("fake_github_rest").GithubRest
Router = world_module("server").Router

pytestmark = pytest.mark.usefixtures("github_schema")

REPO = "davidbzyk/general-environments"
OWNER = "gho_eval" + "1" * 28
HEAD = "bot/aikido-52083655"
URL = f"https://github.com/{REPO}/pull/1"
BASE_TIP, HEAD_TIP = "a" * 40, "b" * 40
PUBLIC = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    .decode()
)


class _StubGit:
    """`main` and one head branch a commit ahead of it, whose merge into `main` gives `clean`."""

    def __init__(self, clean: bool | None) -> None:
        """Keep what the merge test answers (True clean, False a conflict, None git could not tell) and each branch."""
        self.clean = clean
        self.branches = {"main": BASE_TIP, HEAD: HEAD_TIP}

    def refs(self, repo: str) -> dict[str, str]:
        """Each branch's tip."""
        return {f"refs/heads/{name}": tip for name, tip in self.branches.items()}

    def holds(self, repo: str) -> bool:
        """Only the target repository is served."""
        return repo == REPO

    def default_branch(self, repo: str) -> str:
        """The repository opens on `main`."""
        return "main"

    def commits(self, repo: str, base: str, head: str) -> list[dict[str, str]]:
        """The head branch's one commit."""
        if (base, head) != (BASE_TIP, HEAD_TIP):
            return []
        stamp = "2026-12-03T00:00:00Z"
        return [
            {"oid": HEAD_TIP, "headline": "Fix: undici", "body": "", "name": "Owner"}
            | {"email": "7+davidbzyk@users.noreply.github.com", "authored": stamp, "committed": stamp}
        ]

    def merges(self, repo: str, base: str, head: str) -> bool | None:
        """The merge test's answer for the two tips."""
        assert (base, head) == (BASE_TIP, HEAD_TIP)
        return self.clean


def _world(tmp_path: Path, clean: bool | None = True, git: _StubGit | None = None) -> tuple[Any, Any]:
    """The GitHub fake behind the world's router, with pull request 1 open from the head branch."""
    log = Log(tmp_path / "calls.jsonl")
    fake = GithubRest(
        log,
        app_id="42",
        public_key=PUBLIC,
        installations={1: [REPO]},
        users={OWNER: {"login": "davidbzyk", "id": 7, "name": "Owner"}},
        clock=lambda: 1764720000.0,
        git=git or _StubGit(clean),
    )
    fake.open_pull(REPO, 1, head=HEAD, title="Fix: undici", author="davidbzyk")
    return fake, Router(log, [fake])


def _ask(router: Any, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """One GraphQL request through the router, with the sign-in's token, as `gh api graphql` sends it."""
    body = json.dumps({"query": query, "variables": variables}).encode()
    answer = router.answer(Call("POST", "api.github.com", "/graphql", {"authorization": f"token {OWNER}"}, body))
    assert answer.status == 200
    return dict(answer.body)


def _gate(router: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`finish`'s own read and blockers, with its `gh api graphql` call sent through the router instead."""

    def gh(_cwd: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """`gh api graphql`: `-f` sends a string, `-F` a number when it is one."""
        assert args[:2] == ("api", "graphql")
        variables: dict[str, Any] = {}
        for flag, pair in zip(args[2::2], args[3::2], strict=True):
            key, _, value = pair.partition("=")
            variables[key] = int(value) if flag == "-F" and value.isdigit() else value
        body = _ask(router, variables.pop("query"), variables)
        return subprocess.CompletedProcess(list(args), 1 if body.get("errors") else 0, json.dumps(body), "")

    monkeypatch.setattr(finish, "_gh", gh)
    pull, failed = finish._review_state(URL)
    assert failed == "" and pull is not None, failed
    return finish._ready_blockers(pull)


def test_an_open_clean_pull_request_with_no_thread_has_no_blocker(tmp_path, monkeypatch):
    """Open, not a draft, merging cleanly into its base, no thread and no check: `report` may keep `ready`."""
    _, router = _world(tmp_path)
    assert _gate(router, monkeypatch) == []


@pytest.mark.parametrize(("clean", "status"), [(False, "DIRTY"), (None, "UNKNOWN")])
def test_a_head_that_does_not_merge_cleanly_is_blocked_by_its_merge_state(tmp_path, monkeypatch, clean, status):
    """A conflict with the base reads DIRTY, and a merge test git could not run reads UNKNOWN; either blocks."""
    _, router = _world(tmp_path, clean)
    assert _gate(router, monkeypatch) == [f"the pull request's merge state is {status}"]


def test_a_pull_request_whose_head_branch_is_deleted_reads_unknown_and_is_blocked(tmp_path, monkeypatch):
    """The fake keeps the last head commit once the branch is gone, but the merge state then reads UNKNOWN."""
    git = _StubGit(True)
    _, router = _world(tmp_path, git=git)
    assert _gate(router, monkeypatch) == []
    del git.branches[HEAD]
    assert _gate(router, monkeypatch) == ["the pull request's merge state is UNKNOWN"]


def test_an_open_review_thread_blocks_and_a_resolved_one_does_not(tmp_path, monkeypatch):
    """The gate reads the rounds fake's threads: one open blocks, and once resolved the head is clear."""
    fake, router = _world(tmp_path)
    thread = fake.add_thread(REPO, 1, author="gitar-bot", body="This misses a case.", path="README.md", line=3)
    assert _gate(router, monkeypatch) == ["1 review thread is still open"]
    resolve = json.loads((DATA / "gh" / "review-resolve.json").read_text())
    assert "errors" not in _ask(router, resolve["query"], resolve["variables"] | {"threadId": thread})
    assert _gate(router, monkeypatch) == []


def test_the_gate_reads_every_thread_so_an_open_one_after_a_resolved_one_still_blocks(tmp_path, monkeypatch):
    """The gate answer carries every thread: two open threads read as two, and once the first is resolved the second
    still blocks."""
    fake, router = _world(tmp_path)
    first = fake.add_thread(REPO, 1, author="gitar-bot", body="This misses a case.", path="README.md", line=3)
    fake.add_thread(REPO, 1, author="gitar-bot", body="So does this one.", path="README.md", line=5)
    assert _gate(router, monkeypatch) == ["2 review threads are still open"]
    resolve = json.loads((DATA / "gh" / "review-resolve.json").read_text())
    assert "errors" not in _ask(router, resolve["query"], resolve["variables"] | {"threadId": first})
    assert _gate(router, monkeypatch) == ["1 review thread is still open"]


def test_the_gate_answer_has_the_fields_and_types_github_gave(tmp_path):
    """Held to the answer GitHub gave on 2026-12-03 for pull request 3290, except the head commit's check rollup,
    which is null because the world holds no checks, as GitHub's schema allows for a commit with none."""
    fake, router = _world(tmp_path)
    fake.add_thread(REPO, 1, author="gitar-bot", body="This misses a case.", path="README.md", line=3)
    recorded = json.loads((DATA / "gh" / "gate.json").read_text())
    theirs = recorded["answer"]
    theirs["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
    mine = _ask(router, recorded["query"], recorded["variables"] | {"number": 1})

    def shape(value: object) -> object:
        """Each leaf as its type's name and each list as its first item's shape."""
        if isinstance(value, dict):
            return {key: shape(item) for key, item in value.items()}
        if isinstance(value, list):
            return [shape(value[0])] if value else []
        return type(value).__name__

    assert shape(mine) == shape(theirs)


@pytest.mark.parametrize(("merged", "status"), [(True, "UNKNOWN"), (False, "CLEAN")])
def test_a_closed_pull_request_keeps_its_merge_test_and_a_merged_one_reads_unknown(tmp_path, merged, status):
    """As GitHub answered on 2026-12-03: merged pull request 3286 read UNKNOWN and closed 2791 still read CLEAN."""
    fake, router = _world(tmp_path)
    fake.close_pull(REPO, 1, merged=merged)
    recorded = json.loads((DATA / "gh" / "gate.json").read_text())
    pull = _ask(router, recorded["query"], recorded["variables"] | {"number": 1})["data"]["repository"]["pullRequest"]
    assert (pull["state"], pull["mergeStateStatus"]) == ("MERGED" if merged else "CLOSED", status)


@pytest.mark.parametrize(
    "variables", [{}, {"owner": "davidbzyk", "name": "general-environments", "number": 1}], ids=["none", "the-gates"]
)
def test_an_unnamed_query_that_is_not_the_gate_read_is_run_against_the_schema(tmp_path, variables):
    """Another unnamed query runs as GitHub would run it: the world holds no rate limit and GitHub's schema lets one
    be null, so it is answered null, with or without the gate's variables, which it does not use."""
    _, router = _world(tmp_path)
    assert _ask(router, "{ rateLimit { remaining } }", variables) == {"data": {"rateLimit": None}}
