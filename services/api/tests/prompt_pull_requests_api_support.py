"""Opening a pull request from a prompt workspace (2026-10-11): a user token that lives
for one request, answered in the shapes GitHub returned to the probe that day."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from custom_benchmarks_api_support import BODY as BENCHMARK
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    PROMPTS_MANIFEST,
    _linked,
    _listing,
    _picks,
    _put,
    committed,
)
from test_repo_imports_api import COMMIT, REPO, FakeRepo
from test_repo_imports_api import repo as repo_fixture  # noqa: F401 -- a fixture
from repo_sources_api_support import OWNER, STRANGER, recorded

from ge_api.testing import as_user

PROBE = (
    Path(__file__).parents[3] / "packages/ge-core/tests/fixtures/github-app-2026-10-11"
)
ALPHA = "evals/tasks/alpha/instruction.md"
GIT = f"{REPO}/git"


def probed(name: str) -> dict:
    """One body GitHub answered the 2026-10-11 pull-request probe with."""
    return json.loads((PROBE / f"{name}.json").read_text())


def _sha(data: bytes) -> str:
    """A 40-hex id derived from what was sent, so each write answers its own sha."""
    return hashlib.sha1(data).hexdigest()


class FakeWrites:
    """GitHub's branch, commit and pull routes, kept as state and answered in the
    probe's body shapes; every other request goes to the recorded routes."""

    def __init__(self) -> None:
        """A repository whose `main` is the imported commit and holds no pulls."""
        self.requests: list[httpx.Request] = []
        self.refs = {"main": COMMIT}
        self.parents: dict[str, str] = {}
        self.pulls: dict[int, str] = {}
        self.refuse: str | None = None
        self.revoke_status = 204
        self.pull_status = 201
        self.github_user = recorded("user")

    def install(self, api_app) -> None:
        """Answer the app's GitHub calls here first."""
        transport = api_app.state.github_app._client._transport
        fallback = transport.handler
        transport.handler = lambda request: self.answer(request) or fallback(request)

    def sent(self, method: str, suffix: str) -> list[httpx.Request]:
        """The requests made with *method* to a path ending in *suffix*."""
        return [
            r
            for r in self.requests
            if r.method == method and r.url.path.endswith(suffix)
        ]

    def answer(self, request: httpx.Request) -> httpx.Response | None:
        """The stateful answer for a write route, None for anything else."""
        self.requests.append(request)
        path, method = request.url.path, request.method
        if method == "GET" and path == "/user":
            return httpx.Response(200, json=self.github_user)
        if method == "DELETE" and path.endswith("/token"):
            return httpx.Response(self.revoke_status, json={})
        if method == "DELETE" and path.startswith(f"{GIT}/refs/heads/"):
            self.refs.pop(path.removeprefix(f"{GIT}/refs/heads/"), None)
            return httpx.Response(204)
        if self.refuse and path.endswith(self.refuse) and method == "POST":
            return httpx.Response(403, json={"message": "Resource not accessible"})
        if method == "GET" and path.startswith(f"{GIT}/ref/heads/"):
            branch = path.removeprefix(f"{GIT}/ref/heads/")
            if branch not in self.refs:
                return httpx.Response(404, json=probed("git_ref_not_found"))
            body = probed("git_ref")
            body["object"]["sha"] = self.refs[branch]
            return httpx.Response(200, json=body)
        if method == "GET" and path.startswith(f"{GIT}/commits/"):
            sha = path.rpartition("/")[2]
            body = probed("git_commit")
            body["sha"], body["tree"]["sha"] = sha, f"tree-{sha}"[:40]
            return httpx.Response(200, json=body)
        if method == "POST" and path == f"{GIT}/blobs":
            sent = json.loads(request.content)
            body = probed("git_blob_created")
            body["sha"] = _sha(base64.b64decode(sent["content"]))
            return httpx.Response(201, json=body)
        if method == "POST" and path in (f"{GIT}/trees", f"{GIT}/commits"):
            body = probed(
                "git_tree_created" if path.endswith("trees") else "git_commit_created"
            )
            body["sha"] = _sha(request.content)
            if path.endswith("commits"):
                self.parents[body["sha"]] = json.loads(request.content)["parents"][0]
            return httpx.Response(201, json=body)
        if method == "POST" and path == f"{GIT}/refs":
            sent = json.loads(request.content)
            branch = sent["ref"].removeprefix("refs/heads/")
            if branch in self.refs:
                return httpx.Response(422, json=probed("git_ref_exists"))
            self.refs[branch] = sent["sha"]
            return httpx.Response(201, json=probed("git_ref_created"))
        if method == "PATCH" and path.startswith(f"{GIT}/refs/heads/"):
            branch = path.removeprefix(f"{GIT}/refs/heads/")
            sha = json.loads(request.content)["sha"]
            if self.parents.get(sha) != self.refs.get(branch):
                return httpx.Response(422, json=probed("git_ref_not_fast_forward"))
            self.refs[branch] = sha
            return httpx.Response(200, json=probed("git_ref_updated"))
        if method == "POST" and path == f"{REPO}/pulls":
            if self.pull_status != 201:
                return httpx.Response(
                    self.pull_status, json={"message": "Server Error"}
                )
            number = len(self.pulls) + 7
            self.pulls[number] = "open"
            return httpx.Response(201, json=self._pull(number))
        if method == "GET" and path.startswith(f"{REPO}/pulls/"):
            return httpx.Response(200, json=self._pull(int(path.rpartition("/")[2])))
        return None

    def _pull(self, number: int) -> dict:
        """Pull *number* in the probe's shape, open or closed as it stands."""
        body = probed("pull_created" if self.pulls[number] == "open" else "pull_closed")
        body["number"] = number
        body["html_url"] = (
            f"https://github.com{REPO.removeprefix('/repos')}/pull/{number}"
        )
        return body


@pytest.fixture
def repo(repo_fixture):  # noqa: F811 -- the imported fixture, by name
    """The stand-in repository `test_repo_imports_api` builds, installed on the app."""
    return repo_fixture


@pytest.fixture
def writes(api_app, repo) -> FakeWrites:
    """The stateful write routes, installed once the repository is."""
    return FakeWrites()


async def _ready(client, api_app, repo, writes: FakeWrites) -> str:
    """A linked benchmark with one skill edit and one instruction edit; its id."""
    benchmark_id, _ = await _linked(client, repo)
    writes.install(api_app)
    assert (
        await _put(client, benchmark_id, ORCHESTRATOR, b"# Tighter\n")
    ).status_code == 200
    assert (
        await _put(client, benchmark_id, ALPHA, b"Review the diff.\n")
    ).status_code == 200
    return benchmark_id


async def _start(client, benchmark_id: str, user: str = OWNER) -> httpx.Response:
    """Ask where to send *user* to sign in for the pull request."""
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/pull-request/start",
        headers=as_user(user),
    )




async def _push(client, benchmark_id: str, state: str | None = None) -> httpx.Response:
    """Complete the sign-in with GitHub's code, as the owner."""
    if state is None:
        url = (await _start(client, benchmark_id)).json()["authorize_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
    return await client.post(
        f"/custom-benchmarks/{benchmark_id}/prompts/pull-request",
        json={"code": "code", "state": state},
        headers=as_user(OWNER),
    )




















async def _merge_onto_main(
    api_app, writes: FakeWrites, landed: dict[str, bytes]
) -> None:
    """Close the pull as merged and move main to a commit whose tree holds *landed*
    (path to content) over the imported tree."""
    client = api_app.state.github_app._client
    imported = (await client.get(f"https://api.github.com{GIT}/trees/{COMMIT}")).json()
    head = "e" * 40
    tree = [
        {**entry, "sha": FakeRepo._blob_sha(landed[entry["path"]])}
        if entry["path"] in landed
        else entry
        for entry in imported["tree"]
    ]
    for number in writes.pulls:
        writes.pulls[number] = "closed"
    writes.refs["main"] = head
    handler = client._transport.handler
    moved = httpx.Response(200, json={"sha": head, "tree": tree, "truncated": False})
    client._transport.handler = lambda request: (
        moved if request.url.path == f"{GIT}/trees/{head}" else handler(request)
    )


















